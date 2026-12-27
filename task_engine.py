import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path

from downloader import (
    AcquisitionError, AcquisitionStopped, DecryptionError, InputRejected,
    ResourceClient, ResourceSpec, TaskCancelled, TaskWorkspace,
    TLSConnectionError, local_path,
)
from parser import extract_source_url, load_snapshot, parse_with_source
from merger import (
    MergeExecutionError, MergeOutputError, MergeInput, TrackInput,
    SubtitleUnsupported, check_tools, commit_subtitle, merge_streams,
    same_file, validate_output_inputs, validate_webvtt,
)


@dataclass(frozen=True)
class TaskEvent:
    task_id: str
    kind: str
    payload: object = None


@dataclass(frozen=True)
class ExecutionRequest:
    snapshot: object
    settings: object
    variant_index: int
    download_audio: bool
    want_subtitle: bool
    output_path: str
    subtitle_output_path: str
    ffmpeg_path: str
    probe_timeout: float
    cleanup: bool
    marked_groups: tuple = ()
    skip_marked: bool = False
    preview_groups: tuple = ()

    def __post_init__(self):
        if not math.isfinite(self.probe_timeout) or self.probe_timeout <= 0:
            raise InputRejected("ffprobe 超时必须为有限正数")
        for groups in (self.marked_groups, self.preview_groups):
            if (
                not isinstance(groups, tuple)
                or any(type(index) is not int or index < 0 for index in groups)
                or len(set(groups)) != len(groups)
            ):
                raise InputRejected("片段组选择不合法")
        if type(self.skip_marked) is not bool:
            raise InputRejected("跳过开关必须是布尔值")
        if self.preview_groups and self.want_subtitle:
            raise InputRejected("分组预览不输出独立字幕")


@dataclass(frozen=True)
class TrackPlan:
    resources: tuple
    durations: tuple = ()
    initializations: tuple = ()
    discontinuities: tuple = ()

    def all_resources(self):
        return self.resources + tuple(
            resource for resource in self.initializations if resource is not None
        )

    def description(self):
        return (
            tuple(resource.description() for resource in self.resources),
            self.durations,
            tuple(
                resource.description() if resource is not None else None
                for resource in self.initializations
            ),
            self.discontinuities,
        )


def playlist_track(playlist, selected=None):
    segments = playlist.segments if selected is None else tuple(selected)
    if not segments:
        raise InputRejected("选择后没有保留媒体片段")
    boundaries = []
    previous_order = None
    for segment in segments:
        boundaries.append(
            segment.discontinuity
            or (previous_order is not None and segment.order != previous_order + 1)
        )
        previous_order = segment.order
    return TrackPlan(
        tuple(segment.resource for segment in segments),
        tuple(segment.duration for segment in segments),
        tuple(segment.initialization for segment in segments),
        tuple(boundaries),
    )


def select_audio_intervals(playlist, intervals):
    # 不切开音频分片，不用视频组号猜测音频组号。
    tolerance = 0.05
    selected = []
    covered = [0.0] * len(intervals)
    elapsed = 0.0
    for segment in playlist.segments:
        start, end = elapsed, elapsed + segment.duration
        elapsed = end
        for index, (left, right) in enumerate(intervals):
            overlap = min(end, right) - max(start, left)
            if overlap <= 0:
                continue
            if start < left - tolerance or end > right + tolerance:
                raise InputRejected(
                    "独立音轨分片跨越所选边界，不能安全裁剪；"
                    "请取消获取独立音轨，或保留全部片段"
                )
            selected.append(segment)
            covered[index] += overlap
            break
    if any(
        abs(duration - (right - left)) > tolerance
        for duration, (left, right) in zip(covered, intervals)
    ):
        raise InputRejected("独立音轨不能完整对应所选时间范围，已拒绝错位合并")
    return tuple(selected)


@dataclass(frozen=True)
class TaskPlan:
    primary: TrackPlan
    audio: object
    primary_kind: str
    output_path: str
    subtitle_path: str
    subtitle_text: str
    protected_sources: tuple
    identity: str
    previews: tuple = ()


@dataclass(frozen=True)
class TaskResult:
    status: str
    committed_outputs: tuple
    error: str = ""
    category: str = ""


class TaskController:
    ACTIVE = frozenset((
        "preparing", "awaiting_confirmation", "acquiring", "paused",
        "packaging", "validating", "committing", "cancelling",
    ))
    LABELS = {
        "preparing": "准备", "awaiting_confirmation": "等待确认",
        "acquiring": "获取资源", "paused": "已暂停",
        "packaging": "封装", "validating": "验证",
        "committing": "提交", "cancelling": "正在取消",
        "succeeded": "完成", "failed": "失败", "cancelled": "已取消",
    }

    def __init__(self, emit, progress_interval=0.2, speed_window=3.0):
        if (
            not math.isfinite(progress_interval) or progress_interval <= 0
            or not math.isfinite(speed_window) or speed_window <= 0
        ):
            raise InputRejected("进度刷新和速度窗口必须为有限正数")
        self.task_id = uuid.uuid4().hex
        self._emit = emit
        self._condition = threading.Condition(threading.RLock())
        self._state = "idle"
        self._cancelled = False
        self._abort_acquisition = False
        self._answer = None
        self._source_answer = None
        self._source_answered = False
        self._outputs = []
        self._thread = None
        self._started = False
        self._interval = progress_interval
        self._window = speed_window
        self._records = deque()
        self._bytes = 0
        self._started_at = time.monotonic()
        self._last_progress_at = 0.0
        self._last_detail_at = 0.0

    @property
    def state(self):
        with self._condition:
            return self._state

    @property
    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    @property
    def busy(self):
        return self.state in self.ACTIVE or self.alive

    def event(self, kind, payload=None):
        self._emit(TaskEvent(self.task_id, kind, payload))

    def phase(self, state):
        with self._condition:
            if state not in self.ACTIVE:
                raise ValueError("非法执行阶段")
            self.checkpoint()
            self._state = state
            self._condition.notify_all()
            self.event("state", state)

    def notice(self, message):
        self.event("log", message)

    def detail(self, message, force=False):
        # 高频文件读取只刷新状态栏，不逐块写日志或堆积 UI 消息。
        now = time.monotonic()
        with self._condition:
            if not force and now - self._last_detail_at < self._interval:
                return
            self._last_detail_at = now
        self.event("detail", message)

    def record_bytes(self, length):
        now = time.monotonic()
        with self._condition:
            self._bytes += length
            self._records.append((now, length))
            cutoff = now - self._window
            while self._records and self._records[0][0] < cutoff:
                self._records.popleft()

    def progress(self, percent, stage, completed=0, total=0):
        now = time.monotonic()
        with self._condition:
            if percent < 100 and now - self._last_progress_at < self._interval:
                return
            self._last_progress_at = now
            cutoff = now - self._window
            while self._records and self._records[0][0] < cutoff:
                self._records.popleft()
            elapsed = now - self._started_at
            span = now - self._records[0][0] if self._records else 0
            speed = sum(length for _, length in self._records) / span if span > 0.05 else 0
            payload = (
                max(0.0, min(100.0, percent)), stage, completed, total,
                self._bytes, speed, elapsed,
            )
        self.event("progress", payload)

    def _check_stopped_locked(self):
        if self._cancelled:
            raise TaskCancelled("用户取消")
        if self._abort_acquisition:
            raise AcquisitionStopped("同批资源已经停止")

    def check_stopped(self):
        """协调线程观察停止事实，不因暂停而失去失败观察能力。"""
        with self._condition:
            self._check_stopped_locked()

    def checkpoint(self):
        with self._condition:
            while self._state == "paused" and not self._cancelled and not self._abort_acquisition:
                self._condition.wait()
            self._check_stopped_locked()

    def wait_delay(self, delay):
        deadline = time.monotonic() + max(0, delay)
        with self._condition:
            while True:
                self.checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._condition.wait(timeout=min(remaining, 0.2))

    def pause(self):
        with self._condition:
            if self._state == "acquiring" and not self._cancelled:
                self._state = "paused"
                self._condition.notify_all()
                self.event("state", "paused")

    def resume(self):
        with self._condition:
            if self._state == "paused" and not self._cancelled:
                self._state = "acquiring"
                self._condition.notify_all()
                self.event("state", "acquiring")

    def cancel(self):
        with self._condition:
            if self._state not in self.ACTIVE or self._cancelled:
                return
            self._cancelled = True
            self._state = "cancelling"
            self._condition.notify_all()
            self.event("state", "cancelling")

    def stop_acquisition(self):
        with self._condition:
            self._abort_acquisition = True
            self._condition.notify_all()

    def answer(self, accepted):
        with self._condition:
            if self._state == "awaiting_confirmation" and not self._cancelled:
                self._answer = bool(accepted)
                self._condition.notify_all()

    def confirm(self, message):
        with self._condition:
            self._answer = None
            self.phase("awaiting_confirmation")
            self.event("confirm", message)
            while self._answer is None:
                self.checkpoint()
                self._condition.wait(timeout=0.2)
            accepted = self._answer
        if not accepted:
            raise TaskCancelled("用户放弃本次执行")
        self.phase("preparing")

    def output_committed(self, path):
        with self._condition:
            self._outputs.append(path)
        self.event("output_committed", path)

    def commit_output(self, path, submit):
        """将取消裁决、文件提交和提交事实记录排序为一个控制事务。

        submit 由输出事务提供，负责实际文件替换。
        本方法不构建路径、不验证媒体，也不承担临时文件清理。
        取消先获得锁则拒绝提交；提交先获得锁则完成并记录该输出，
        后续取消不能把它描述成未提交。
        """
        with self._condition:
            self.checkpoint()
            submit()
            self.output_committed(path)

    def answer_source(self, value):
        with self._condition:
            if self._state == "awaiting_confirmation" and not self._cancelled:
                self._source_answer = value
                self._source_answered = True
                self._condition.notify_all()

    def require_source(self, message):
        while True:
            with self._condition:
                self._source_answer = None
                self._source_answered = False
                self.phase("awaiting_confirmation")
                self.event("source_required", message)
                while not self._source_answered:
                    self.checkpoint()
                    self._condition.wait(timeout=0.2)
                answer = self._source_answer
            if answer is None:
                raise TaskCancelled("已取消补充来源；未启动媒体下载")
            try:
                uri = extract_source_url(answer)
            except InputRejected as error:
                message = str(error)
                continue
            self.phase("preparing")
            return uri

    def start_preview(self, source, settings):
        self._start(self._preview, (source, settings))

    def start_group_inspection(self, snapshot, settings, variant_index):
        self._start(self._inspect_groups, (snapshot, settings, variant_index))

    def start_execution(self, request):
        self._start(self._execute, (request,))

    def _start(self, operation, arguments):
        with self._condition:
            if self._started:
                raise RuntimeError("控制器不能重复启动")
            self._started = True
            self.phase("preparing")
            self._thread = threading.Thread(
                target=self._worker, args=(operation, arguments),
                name="steamdesk-task-" + self.task_id, daemon=True,
            )
            self._thread.start()

    def _worker(self, operation, arguments):
        result = None
        try:
            operation(*arguments)
            result = TaskResult("succeeded", tuple(self._outputs))
        except TaskCancelled as error:
            result = TaskResult("cancelled", tuple(self._outputs), str(error), "cancelled")
        except InputRejected as error:
            result = TaskResult("failed", tuple(self._outputs), str(error), "input")
        except DecryptionError as error:
            result = TaskResult("failed", tuple(self._outputs), str(error), "decryption")
        except TLSConnectionError as error:
            stage = self.LABELS.get(self.state, self.state)
            result = TaskResult(
                "failed", tuple(self._outputs),
                f"失败阶段：{stage}\n{error}",
                "tls_certificate" if error.certificate_failure else "tls_connection",
            )
        except AcquisitionError as error:
            stage = self.LABELS.get(self.state, self.state)
            result = TaskResult(
                "failed", tuple(self._outputs),
                f"失败阶段：{stage}\n{error}", "acquisition",
            )
        except MergeExecutionError as error:
            result = TaskResult("failed", tuple(self._outputs), str(error), "packaging")
        except MergeOutputError as error:
            result = TaskResult("failed", tuple(self._outputs), str(error), "validation_or_commit")
        except OSError:
            result = TaskResult(
                "failed", tuple(self._outputs),
                "文件系统操作失败，请检查路径、权限和磁盘空间", "filesystem",
            )
        finally:
            if result is None:
                result = TaskResult(
                    "failed", tuple(self._outputs),
                    "工作线程出现未预期程序缺陷，请查看原始线程异常",
                    "program_defect",
                )
            with self._condition:
                self._state = result.status
                self._condition.notify_all()
            self.event("worker_finished", result)

    def _preview(self, source, settings):
        client = ResourceClient(settings, self)
        try:
            snapshot = load_snapshot(source, client)
            self.checkpoint()
            self.event("snapshot", (snapshot, settings))
        finally:
            client.close()

    def _inspect_groups(self, snapshot, settings, variant_index):
        if snapshot.kind != "master":
            raise InputRejected("当前输入不是主列表")
        if not 0 <= variant_index < len(snapshot.variants):
            raise InputRejected("请先选择主媒体")
        client = ResourceClient(settings, self)
        try:
            loaded = dict(snapshot.cached_playlists)
            self._playlist(
                snapshot.variants[variant_index].uri, snapshot, client, loaded
            )
            self.checkpoint()
            self.event("snapshot", (
                replace(snapshot, cached_playlists=tuple(loaded.items())), settings
            ))
        finally:
            client.close()

    def _playlist(self, uri, snapshot, client, loaded):
        if uri in loaded:
            return loaded[uri]
        text, final_uri = client.read_text(uri)
        playlist, _ = parse_with_source(text, final_uri, client)
        loaded[uri] = playlist
        return playlist

    def _plan(self, request, client):
        snapshot = request.snapshot
        loaded = dict(snapshot.cached_playlists)
        output = os.path.abspath(request.output_path)
        subtitle_path = os.path.abspath(request.subtitle_output_path)
        protected = []
        audio_plan = None
        audio_media = None
        primary_kind = "auto"
        subtitle_candidates = ()
        if snapshot.kind == "directory":
            files = tuple(
                path for path in snapshot.directory_files if not same_file(path, output)
            )
            video = tuple(
                path for path in files if os.path.splitext(path)[1].lower() in (".ts", ".mp4", ".mkv")
            )
            audio = tuple(
                path for path in files if os.path.splitext(path)[1].lower() in (".aac", ".m4a")
            )
            if video and audio:
                raise InputRejected("目录混合主媒体和独立音频，缺少明确关联，不能猜测")
            selected = video or audio
            if not selected:
                raise InputRejected("排除输出后没有媒体")
            primary = TrackPlan(tuple(ResourceSpec(Path(path).as_uri()) for path in selected))
            if not video:
                primary_kind = "audio"
            protected.extend(selected)
        else:
            if snapshot.kind == "master":
                if not 0 <= request.variant_index < len(snapshot.variants):
                    raise InputRejected("未选择有效主媒体")
                variant = snapshot.variants[request.variant_index]
                media = self._playlist(variant.uri, snapshot, client, loaded)
                if (media.read_uri or media.uri).startswith("file:"):
                    protected.append(local_path(media.read_uri or media.uri))
                audio_candidates = tuple(
                    track for track in snapshot.audio
                    if track.group_id == variant.audio_group and track.uri
                )
                if request.download_audio:
                    if len(audio_candidates) > 1:
                        raise InputRejected("匹配组有多个独立音轨，当前不能隐式任选")
                    if audio_candidates:
                        audio_media = self._playlist(
                            audio_candidates[0].uri, snapshot, client, loaded
                        )
                        audio_plan = playlist_track(audio_media)
                        if (audio_media.read_uri or audio_media.uri).startswith("file:"):
                            protected.append(local_path(
                                audio_media.read_uri or audio_media.uri
                            ))
                subtitle_candidates = tuple(
                    track for track in snapshot.subtitles
                    if track.group_id == variant.subtitle_group and track.uri
                )
            else:
                media = snapshot.media
            primary = playlist_track(media)
            if snapshot.uri.startswith("file:"):
                protected.append(local_path(snapshot.uri))

        complete_primary = primary
        complete_audio = audio_plan
        previews = []
        filtered = False
        if snapshot.source and os.path.isfile(snapshot.source):
            protected.append(os.path.abspath(snapshot.source))
        if snapshot.kind == "directory":
            if request.preview_groups or (request.skip_marked and request.marked_groups):
                raise InputRejected("无列表目录没有不连续分组")
        else:
            if (media.read_uri or media.uri).startswith("file:"):
                protected.append(local_path(media.read_uri or media.uri))
            groups = media.groups
            valid = set(range(len(groups)))
            if (
                set(request.marked_groups) - valid
                or set(request.preview_groups) - valid
            ):
                raise InputRejected("所选分组已经失效，请重新查看")
            if request.preview_groups:
                keep = set(request.preview_groups)
            elif request.skip_marked:
                keep = valid - set(request.marked_groups)
            else:
                keep = valid
            selected_groups = tuple(group for group in groups if group.index in keep)
            selected_segments = tuple(
                segment for group in selected_groups for segment in group.segments
            )
            primary = playlist_track(media, selected_segments)
            filtered = len(selected_segments) != len(media.segments)
            intervals = []
            for group in selected_groups:
                if intervals and abs(intervals[-1][1] - group.start) < 0.000001:
                    intervals[-1] = (intervals[-1][0], group.end)
                else:
                    intervals.append((group.start, group.end))
            if filtered and audio_media is not None:
                audio_plan = playlist_track(
                    audio_media, select_audio_intervals(audio_media, tuple(intervals))
                )
            if request.preview_groups:
                stem, extension = os.path.splitext(output)
                for group in selected_groups:
                    preview_audio = None
                    if audio_media is not None:
                        preview_audio = playlist_track(
                            audio_media,
                            select_audio_intervals(
                                audio_media, ((group.start, group.end),)
                            ),
                        )
                    previews.append((
                        f"{stem}.preview_group_{group.index + 1:03d}{extension}",
                        playlist_track(media, group.segments), preview_audio,
                    ))
            if filtered:
                self.notice(
                    f"本次选择 {len(selected_segments)}/{len(media.segments)} 个片段，"
                    f"资源计划时长 {sum(primary.durations):.3f} 秒；原始列表未修改"
                )

        subtitle_text = ""
        want_subtitle = request.want_subtitle
        if filtered and want_subtitle:
            self.confirm(
                "跳过片段会改变视频时间线，当前不重新计时独立字幕。\n\n"
                "是否继续，本次不输出独立字幕？"
            )
            want_subtitle = False
        if want_subtitle:
            if not subtitle_candidates:
                self.confirm(
                    "你希望输出字幕，但所选源未声明可获取的独立字幕。\n"
                    "这不代表画面没有烧录字幕。\n\n是否继续，仅生成主媒体？"
                )
            elif len(subtitle_candidates) > 1:
                self.confirm(
                    "匹配组包含多个字幕，当前尚未提供语言选择。\n\n"
                    "是否继续，本次不输出独立字幕？"
                )
            else:
                text, final_uri = client.read_text(subtitle_candidates[0].uri)
                try:
                    subtitle_text = validate_webvtt(text)
                except SubtitleUnsupported as error:
                    self.confirm(
                        f"源提供字幕，但当前不能正确处理该结构：\n{error}\n\n"
                        "是否继续，仅生成主媒体？"
                    )
                if final_uri.startswith("file:"):
                    protected.append(local_path(final_uri))

        resources = primary.all_resources() + (
            audio_plan.all_resources() if audio_plan else ()
        )
        for resource in resources:
            for uri in (
                resource.uri,
                resource.key.uri if resource.key is not None else "",
            ):
                if uri.startswith("file:"):
                    protected.append(local_path(uri))
        protected = list(dict.fromkeys(protected))
        outputs = tuple(path for path, _, _ in previews) or (output,)
        for target in outputs:
            validate_output_inputs(target, protected)
            validate_output_inputs(
                target, tuple(other for other in outputs if other != target)
            )
            if os.path.exists(target):
                self.confirm(f"媒体输出已存在：\n{target}\n\n是否覆盖？")
        if subtitle_text:
            validate_output_inputs(subtitle_path, protected + list(outputs))
        if subtitle_text and os.path.exists(subtitle_path):
            self.confirm(f"本次字幕属于必需输出，目标已存在：\n{subtitle_path}\n\n是否覆盖？")
        identity = hashlib.sha256(json.dumps(
            {
                "version": 2,
                "primary": complete_primary.description(),
                "audio": complete_audio.description() if complete_audio else None,
                "kind": primary_kind, "settings": request.settings.identity(),
            },
            ensure_ascii=False, sort_keys=True,
        ).encode("utf-8")).hexdigest()
        return TaskPlan(
            primary, audio_plan, primary_kind, output,
            subtitle_path if subtitle_text else "", subtitle_text,
            tuple(protected), identity, tuple(previews),
        )

    def _acquire(self, plan, client, workspace):
        resources = tuple(dict.fromkeys(
            plan.primary.all_resources()
            + (plan.audio.all_resources() if plan.audio else ())
        ))
        if not resources:
            raise InputRejected("计划没有资源")
        results = {}
        succeeded = False
        self.phase("acquiring")
        pool = ThreadPoolExecutor(max_workers=client.settings.threads)
        active = {}
        next_index = 0
        try:
            while next_index < len(resources) or active:
                self.check_stopped()
                if active:
                    completed, _ = wait(
                        tuple(active), timeout=0.1,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in completed:
                        resource = active.pop(future)
                        results[resource] = future.result()
                    if completed:
                        self.progress(
                            len(results) / len(resources) * 100,
                            "获取资源", len(results), len(resources),
                        )
                with self._condition:
                    self._check_stopped_locked()
                    if self._state != "paused":
                        while (
                            next_index < len(resources)
                            and len(active) < client.settings.threads
                        ):
                            resource = resources[next_index]
                            future = pool.submit(client.acquire, resource, workspace)
                            active[future] = resource
                            next_index += 1
                    elif not active:
                        self._condition.wait(timeout=0.1)
            self.checkpoint()
            succeeded = True
            return results
        finally:
            if not succeeded:
                self.stop_acquisition()
                for future in active:
                    future.cancel()
            pool.shutdown(wait=True, cancel_futures=True)

    def _execute(self, request):
        client = ResourceClient(request.settings, self)
        try:
            self.notice(
                "[工具检查] 开始执行前检查，尚未开始媒体资源获取或封装。\n"
                f"本次冻结的 FFmpeg 路径：{request.ffmpeg_path}\n"
                "检查顺序：FFmpeg -version → 同目录 ffprobe -version\n"
                f"每次调用等待上限：{request.probe_timeout:g} 秒"
            )
            ffmpeg, ffprobe = check_tools(request.ffmpeg_path, request.probe_timeout)
            self.notice(
                "[工具检查] 两项版本检查均已通过。\n"
                f"FFmpeg：{ffmpeg}\n"
                f"ffprobe：{ffprobe}"
            )
            self.checkpoint()
            tool_paths = (ffmpeg, ffprobe)
            validate_output_inputs(request.output_path, tool_paths)
            if request.want_subtitle:
                validate_output_inputs(request.subtitle_output_path, tool_paths)

            plan = self._plan(request, client)
            self.event("plan", plan)
            client.prepare_keys(
                plan.primary.all_resources()
                + (plan.audio.all_resources() if plan.audio else ())
            )
            self.checkpoint()
            with TaskWorkspace(
                os.path.dirname(plan.output_path), plan.identity, self.notice
            ) as workspace:
                acquired = self._acquire(plan, client, workspace)

                def track_input(track):
                    return TrackInput(
                        tuple(acquired[resource] for resource in track.resources),
                        track.durations,
                        tuple(
                            acquired[resource] if resource is not None else ""
                            for resource in track.initializations
                        ),
                        track.discontinuities,
                    )

                protected = (
                    tuple(acquired.values()) + plan.protected_sources + tool_paths
                    + (workspace.manifest_path, workspace.lock_path)
                )
                outputs = plan.previews or (
                    (plan.output_path, plan.primary, plan.audio),
                )
                output_paths = tuple(path for path, _, _ in outputs)
                for target in output_paths:
                    validate_output_inputs(target, protected)
                    validate_output_inputs(
                        target, tuple(
                            other for other in output_paths if other != target
                        )
                    )
                if plan.subtitle_text:
                    validate_output_inputs(
                        plan.subtitle_path, protected + output_paths
                    )
                for target, primary_plan, audio_plan in outputs:
                    self.checkpoint()
                    self.notice("正在处理输出：" + os.path.basename(target))
                    merge_streams(
                        MergeInput(
                            track_input(primary_plan), target, ffmpeg, ffprobe,
                            track_input(audio_plan) if audio_plan else None,
                            plan.primary_kind,
                        ), self, request.probe_timeout,
                    )
                if plan.subtitle_text:
                    self.checkpoint()
                    commit_subtitle(plan.subtitle_text, plan.subtitle_path, self)
                if request.cleanup and not plan.previews:
                    workspace.cleanup(tuple(acquired.values()))
                self.progress(100, "全部必需输出已提交")
        finally:
            client.close()