import hashlib
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from downloader import (
    InputRejected, KeyDeclaration, ResourceSpec, local_path, source_uri,
)


@dataclass(frozen=True)
class Segment:
    resource: ResourceSpec
    duration: float
    order: int
    sequence: int
    initialization: object = None
    discontinuity: bool = False


@dataclass(frozen=True)
class PlaylistGroup:
    index: int
    start: float
    end: float
    segments: tuple

    @property
    def duration(self):
        return self.end - self.start


@dataclass(frozen=True)
class MediaPlaylist:
    uri: str
    segments: tuple
    target_duration: float
    read_uri: str = ""

    @property
    def duration(self):
        return sum(segment.duration for segment in self.segments)

    @property
    def groups(self):
        groups = []
        current = []
        start = 0.0
        elapsed = 0.0
        for segment in self.segments:
            if segment.discontinuity and current:
                groups.append(PlaylistGroup(
                    len(groups), start, elapsed, tuple(current)
                ))
                current = []
                start = elapsed
            current.append(segment)
            elapsed += segment.duration
        if current:
            groups.append(PlaylistGroup(
                len(groups), start, elapsed, tuple(current)
            ))
        return tuple(groups)


@dataclass(frozen=True)
class StreamVariant:
    uri: str
    bandwidth: int = 0
    resolution: str = ""
    codecs: str = ""
    frame_rate: str = ""
    audio_group: str = ""
    subtitle_group: str = ""
    group_id: str = ""
    name: str = ""
    language: str = ""
    default: bool = False


@dataclass(frozen=True)
class InputSnapshot:
    uri: str
    kind: str
    media: object = None
    variants: tuple = ()
    audio: tuple = ()
    subtitles: tuple = ()
    cached_playlists: tuple = ()
    directory_files: tuple = ()
    source: str = ""


class SourceRequired(InputRejected):
    """本地列表缺少解析网络相对引用所需的基础位置。"""


def extract_source_url(text):
    candidates = tuple(dict.fromkeys(
        re.findall(r"https?://[^\s<>\"']+", text.strip())
    ))
    playlists = tuple(
        candidate for candidate in candidates
        if urlsplit(candidate).path.lower().endswith(".m3u8")
    )
    choices = playlists or candidates
    if len(choices) != 1:
        raise InputRejected(
            "请粘贴唯一的当前 M3U8 完整网址，或包含该请求网址的信息"
        )
    uri = choices[0]
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError as error:
        raise InputRejected("来源网址格式不合法") from error
    if not parts.hostname or parts.username or parts.password:
        raise InputRejected("来源必须是有效 HTTP/HTTPS 网址，不能内嵌用户名密码")
    return uri


def resolve_uri(reference, base, remote_base=""):
    try:
        reference_parts = urlsplit(reference)
        base_parts = urlsplit(base)
        if base_parts.scheme.lower() == "file" and not reference_parts.scheme:
            if reference_parts.netloc:
                # //host/path 需要网络协议上下文，不能当作本地 UNC 猜测。
                if not remote_base:
                    raise SourceRequired("列表包含协议相对网络地址，需要补充原始列表网址")
                uri = urljoin(remote_base, reference)
            else:
                local_uri = urljoin(base, reference)
                if os.path.isfile(local_path(local_uri)):
                    uri = local_uri
                elif remote_base:
                    uri = urljoin(remote_base, reference)
                else:
                    raise SourceRequired(
                        "列表包含找不到本地文件的相对引用，需要补充原始列表网址"
                    )
        else:
            uri = urljoin(base, reference)
        parts = urlsplit(uri)
    except ValueError as error:
        if isinstance(error, InputRejected):
            raise
        raise InputRejected("资源 URI 不合法") from error
    if parts.scheme.lower() not in ("http", "https", "file"):
        raise InputRejected("资源协议不受支持")
    return uri


def parse_with_source(text, read_uri, client, master=False):
    parse = parse_master if master else parse_media
    remote_base = ""
    while True:
        try:
            parsed = parse(text, read_uri, remote_base)
            return parsed, remote_base or read_uri
        except SourceRequired as error:
            # 重用已读取正文；本地已存在的引用仍以 read_uri 解析。
            remote_base = client.control.require_source(str(error))


def attributes(line):
    if ":" not in line:
        raise InputRejected("列表属性缺少分隔符")
    text = line.split(":", 1)[1]
    result = {}
    position = 0
    pattern = re.compile(r'([A-Z0-9-]+)=(?:"([^"\r\n]*)"|([^,"\r\n]+))')
    while position < len(text):
        match = pattern.match(text, position)
        if match is None:
            raise InputRejected("列表属性格式不合法")
        name = match.group(1)
        if name in result:
            raise InputRejected("列表属性重复")
        result[name] = match.group(2) if match.group(2) is not None else match.group(3)
        position = match.end()
        if position < len(text):
            if text[position] != "," or position + 1 == len(text):
                raise InputRejected("列表属性分隔格式不合法")
            position += 1
    if not result:
        raise InputRejected("列表属性为空")
    return result


def natural_order(path):
    name = os.path.basename(path).lower()
    numbers = tuple(int(value) for value in re.findall(r"\d+", name))
    return (0 if name.startswith("_init") else 1, 0 if numbers else 1, numbers, name)


def _lines(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "#EXTM3U":
        raise InputRejected("M3U8 必须以 #EXTM3U 开头")
    return lines


def _positive_number(text, label):
    try:
        value = float(text)
    except ValueError as error:
        raise InputRejected(f"{label}不合法") from error
    if not math.isfinite(value) or value <= 0:
        raise InputRejected(f"{label}必须为有限正数")
    return value


def _byte_range(text, resource_uri, previous):
    match = re.fullmatch(r"([0-9]+)(?:@([0-9]+))?", text)
    if match is None or int(match.group(1)) <= 0:
        raise InputRejected("BYTERANGE 必须是正长度及可选非负偏移")
    length = int(match.group(1))
    if match.group(2) is not None:
        offset = int(match.group(2))
    else:
        if previous is None or previous[0] != resource_uri:
            raise InputRejected("隐式 BYTERANGE 缺少紧邻的同资源范围")
        offset = previous[1] + previous[2]
    return offset, length


MEDIA_TAGS = frozenset({
    "#EXTM3U", "#EXTINF", "#EXT-X-VERSION", "#EXT-X-TARGETDURATION",
    "#EXT-X-MEDIA-SEQUENCE", "#EXT-X-ENDLIST", "#EXT-X-PLAYLIST-TYPE",
    "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-KEY", "#EXT-X-MAP",
    "#EXT-X-BYTERANGE", "#EXT-X-DISCONTINUITY",
    "#EXT-X-DISCONTINUITY-SEQUENCE", "#EXT-X-ALLOW-CACHE",
    "#EXT-X-PROGRAM-DATE-TIME", "#EXT-X-DATERANGE",
})
MASTER_TAGS = frozenset({
    "#EXTM3U", "#EXT-X-VERSION", "#EXT-X-INDEPENDENT-SEGMENTS",
    "#EXT-X-MEDIA", "#EXT-X-STREAM-INF", "#EXT-X-SESSION-DATA",
})
VALUELESS_TAGS = frozenset({
    "#EXTM3U", "#EXT-X-ENDLIST", "#EXT-X-INDEPENDENT-SEGMENTS",
    "#EXT-X-DISCONTINUITY",
})
UNSUPPORTED_TAG_REASONS = {
    "#EXT-X-START": "尚未实现起播偏移选择；完整输出不静默忽略该选择",
    "#EXT-X-GAP": "列表声明资源缺口；当前不生成掩盖缺片的完整输出",
    "#EXT-X-I-FRAMES-ONLY": "这是 I-frame 专用媒体，不是普通完整视频",
    "#EXT-X-I-FRAME-STREAM-INF": "尚未实现 I-frame 专用轨道选择",
    "#EXT-X-SESSION-KEY": "尚未实现主列表会话密钥与媒体密钥的关联",
    "#EXT-X-PART": "尚未实现低延迟部分片段",
    "#EXT-X-PART-INF": "尚未实现低延迟部分片段",
    "#EXT-X-PRELOAD-HINT": "尚未实现预加载与持续获取",
    "#EXT-X-SERVER-CONTROL": "尚未实现低延迟服务端控制",
    "#EXT-X-SKIP": "尚未实现增量列表及被跳过历史片段恢复",
    "#EXT-X-RENDITION-REPORT": "尚未实现低延迟轨道同步",
    "#EXT-X-DEFINE": "尚未实现 HLS 变量展开",
    "#EXT-X-CONTENT-STEERING": "尚未实现内容转向与路径选择",
}


def _metadata_date(value, label):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise InputRejected(f"{label}必须是有效 ISO 日期时间") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InputRejected(f"{label}必须包含时区")
    return parsed


def _validate_metadata_tag(tag, value):
    # 这些声明不参与片段选择、解密或重排。接受不等于解释为广告，
    # 也不授权根据其 URI 发起额外请求。
    if tag == "#EXT-X-ALLOW-CACHE":
        if value not in ("YES", "NO"):
            raise InputRejected("ALLOW-CACHE 必须为 YES 或 NO")
    elif tag == "#EXT-X-PROGRAM-DATE-TIME":
        _metadata_date(value, "PROGRAM-DATE-TIME")
    elif tag == "#EXT-X-DATERANGE":
        declaration = attributes(tag + ":" + value)
        if not declaration.get("ID") or not declaration.get("START-DATE"):
            raise InputRejected("DATERANGE 必须包含 ID 和 START-DATE")
        start = _metadata_date(declaration["START-DATE"], "DATERANGE START-DATE")
        if "END-DATE" in declaration:
            end = _metadata_date(declaration["END-DATE"], "DATERANGE END-DATE")
            if end < start:
                raise InputRejected("DATERANGE END-DATE 不能早于 START-DATE")
        for name in ("DURATION", "PLANNED-DURATION"):
            if name in declaration:
                try:
                    duration = float(declaration[name])
                except ValueError as error:
                    raise InputRejected(f"DATERANGE {name}不合法") from error
                if not math.isfinite(duration) or duration < 0:
                    raise InputRejected(f"DATERANGE {name}必须为有限非负数")
        if "END-ON-NEXT" in declaration and (
            declaration["END-ON-NEXT"] != "YES"
            or not declaration.get("CLASS")
            or "END-DATE" in declaration or "DURATION" in declaration
        ):
            raise InputRejected("DATERANGE END-ON-NEXT 声明不合法")
    elif tag == "#EXT-X-SESSION-DATA":
        declaration = attributes(tag + ":" + value)
        if (
            not declaration.get("DATA-ID")
            or ("VALUE" in declaration) == ("URI" in declaration)
            or ("URI" in declaration and not declaration["URI"])
            or ("LANGUAGE" in declaration and "VALUE" not in declaration)
            or set(declaration) - {"DATA-ID", "VALUE", "URI", "LANGUAGE"}
        ):
            raise InputRejected("SESSION-DATA 必须声明 DATA-ID 和唯一的 VALUE/URI")


def _check_playlist_tags(lines, accepted, kind):
    unsupported = {}
    malformed = []
    for number, line in enumerate(lines, start=1):
        if not line.startswith("#EXT"):
            continue
        tag, separator, value = line.partition(":")
        if tag not in accepted:
            reason = UNSUPPORTED_TAG_REASONS.get(tag)
            if reason is None:
                if tag in MEDIA_TAGS or tag in MASTER_TAGS:
                    reason = f"该标签不属于当前{kind}的有效位置"
                else:
                    reason = "尚无明确实现契约，不能安全忽略"
            unsupported.setdefault(tag, (number, reason))
            continue
        if tag in VALUELESS_TAGS:
            if separator:
                malformed.append(f"第 {number} 行：{tag}不能带值")
        elif not separator or not value:
            malformed.append(f"第 {number} 行：{tag}缺少值")
        else:
            try:
                _validate_metadata_tag(tag, value)
            except InputRejected as error:
                malformed.append(f"第 {number} 行：{error}")
    if unsupported or malformed:
        details = [
            f"第 {number} 行：{tag} — {reason}"
            for tag, (number, reason) in unsupported.items()
        ] + malformed
        raise InputRejected(
            f"{kind}标签检查未通过；已一次列出本份列表的全部标签问题：\n"
            + "\n".join(details)
            + "\n请使用已结束的普通点播媒体列表；"
              "不要删除影响播放、加密、缺片或时间线的标签来绕过检查。"
        )


def parse_media(text, uri, remote_base=""):
    lines = _lines(text)
    _check_playlist_tags(lines, MEDIA_TAGS, "媒体列表")
    segments = []
    pending = None
    pending_range = None
    target = 0.0
    ended = False
    sequence = 0
    sequence_seen = False
    key = None
    explicit_iv = None
    declaration_index = 0
    initialization = None
    previous_segment_range = None
    pending_discontinuity = False
    discontinuity_seen = False
    discontinuity_sequence_seen = False

    for line in lines[1:]:
        if line.startswith("#EXT") and ended:
            raise InputRejected("结束标签之后不能继续声明 HLS 内容")
        if line == "#EXT-X-DISCONTINUITY":
            pending_discontinuity = True
            discontinuity_seen = True
        elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
            value = line.split(":", 1)[1]
            if (
                discontinuity_sequence_seen or discontinuity_seen
                or segments or pending is not None
                or re.fullmatch(r"[0-9]+", value) is None
            ):
                raise InputRejected(
                    "DISCONTINUITY-SEQUENCE 必须在片段和接缝之前唯一声明"
                )
            discontinuity_sequence_seen = True
        elif line.startswith("#EXT-X-KEY:"):
            attrs = attributes(line)
            method = attrs.get("METHOD")
            if method == "NONE":
                if set(attrs) != {"METHOD"}:
                    raise InputRejected("METHOD=NONE 不能包含密钥参数")
                key, explicit_iv = None, None
            elif method == "AES-128":
                if (
                    not attrs.get("URI")
                    or attrs.get("KEYFORMAT", "identity") != "identity"
                    or attrs.get("KEYFORMATVERSIONS", "1") != "1"
                    or set(attrs) - {"METHOD", "URI", "IV", "KEYFORMAT", "KEYFORMATVERSIONS"}
                ):
                    raise InputRejected("当前仅支持标准 identity AES-128 密钥声明")
                explicit_iv = None
                if "IV" in attrs:
                    if re.fullmatch(r"0[xX][0-9a-fA-F]{1,32}", attrs["IV"]) is None:
                        raise InputRejected("AES IV 必须是不超过 128 位的十六进制整数")
                    explicit_iv = int(attrs["IV"], 16).to_bytes(16, "big")
                declaration_index += 1
                scope = hashlib.sha256(
                    (uri + "\n" + str(declaration_index)).encode("utf-8")
                ).hexdigest()
                key = KeyDeclaration(
                    resolve_uri(attrs["URI"], uri, remote_base), scope
                )
            else:
                raise InputRejected("当前不支持该加密方法或 DRM")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = attributes(line)
            if not attrs.get("URI") or set(attrs) - {"URI", "BYTERANGE"}:
                raise InputRejected("MAP 声明不合法")
            map_uri = resolve_uri(attrs["URI"], uri, remote_base)
            map_range = None
            if "BYTERANGE" in attrs:
                if "@" not in attrs["BYTERANGE"]:
                    raise InputRejected("MAP BYTERANGE 必须显式声明偏移")
                map_range = _byte_range(attrs["BYTERANGE"], map_uri, None)
            if key is not None and explicit_iv is None:
                raise InputRejected("AES-128 加密的 MAP 必须提供显式 IV")
            initialization = ResourceSpec(
                map_uri, map_range, key, explicit_iv if key else b""
            )
        elif line.startswith("#EXT-X-BYTERANGE:"):
            if pending_range is not None:
                raise InputRejected("同一片段重复声明 BYTERANGE")
            pending_range = line.split(":", 1)[1]
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            value = line.split(":", 1)[1]
            if (
                sequence_seen or segments or pending is not None
                or re.fullmatch(r"[0-9]+", value) is None
            ):
                raise InputRejected("MEDIA-SEQUENCE 必须在片段之前唯一声明")
            sequence = int(value)
            if sequence >= 2 ** 128:
                raise InputRejected("媒体序列号超出 AES IV 范围")
            sequence_seen = True
        elif line == "#EXT-X-ENDLIST":
            if pending is not None or pending_range is not None:
                raise InputRejected("结束标签之前仍有未完成片段")
            ended = True
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = _positive_number(line.split(":", 1)[1], "TARGETDURATION")
        elif line.startswith("#EXTINF:"):
            if pending is not None:
                raise InputRejected("EXTINF 缺少资源")
            pending = _positive_number(
                line.split(":", 1)[1].split(",", 1)[0], "片段时长"
            )
        elif not line.startswith("#"):
            if pending is None or ended:
                raise InputRejected("资源行缺少时长或出现在结束标签之后")
            resource_uri = resolve_uri(line, uri, remote_base)
            byte_range = (
                _byte_range(pending_range, resource_uri, previous_segment_range)
                if pending_range is not None else None
            )
            media_sequence = sequence + len(segments)
            if media_sequence >= 2 ** 128:
                raise InputRejected("媒体序列号超出 AES IV 范围")
            iv = (
                explicit_iv if explicit_iv is not None
                else media_sequence.to_bytes(16, "big")
            ) if key else b""
            segments.append(Segment(
                ResourceSpec(resource_uri, byte_range, key, iv),
                pending, len(segments), media_sequence, initialization,
                pending_discontinuity,
            ))
            pending_discontinuity = False
            previous_segment_range = (
                (resource_uri, byte_range[0], byte_range[1])
                if byte_range is not None else None
            )
            pending, pending_range = None, None

    if pending is not None or pending_range is not None or not segments:
        raise InputRejected("媒体列表为空或最后一个片段缺少资源")
    if not ended:
        raise InputRejected("列表尚未结束，当前版本未启用持续录制")
    return MediaPlaylist(remote_base or uri, tuple(segments), target, uri)


def parse_master(text, uri, remote_base=""):
    lines = _lines(text)
    _check_playlist_tags(lines, MASTER_TAGS, "主列表")
    variants, audio, subtitles = [], [], []
    pending = None
    for line in lines[1:]:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = attributes(line)
            rendition = StreamVariant(
                uri=resolve_uri(attrs["URI"], uri, remote_base) if attrs.get("URI") else "",
                group_id=attrs.get("GROUP-ID", ""),
                name=attrs.get("NAME", ""), language=attrs.get("LANGUAGE", ""),
                default=attrs.get("DEFAULT", "").upper() == "YES",
            )
            if attrs.get("TYPE") == "AUDIO":
                audio.append(rendition)
            elif attrs.get("TYPE") == "SUBTITLES":
                subtitles.append(rendition)
        elif line.startswith("#EXT-X-STREAM-INF:"):
            if pending is not None:
                raise InputRejected("主列表声明缺少资源")
            pending = attributes(line)
        elif not line.startswith("#"):
            if pending is None:
                raise InputRejected("主列表出现无关联 URI")
            try:
                bandwidth = int(pending.get("BANDWIDTH", "0"))
            except ValueError as error:
                raise InputRejected("主列表带宽不合法") from error
            if bandwidth < 0:
                raise InputRejected("主列表带宽不能为负数")
            variants.append(StreamVariant(
                uri=resolve_uri(line, uri, remote_base), bandwidth=bandwidth,
                resolution=pending.get("RESOLUTION", ""),
                codecs=pending.get("CODECS", ""),
                frame_rate=pending.get("FRAME-RATE", ""),
                audio_group=pending.get("AUDIO", ""),
                subtitle_group=pending.get("SUBTITLES", ""),
            ))
            pending = None
    if pending is not None or not variants:
        raise InputRejected("主列表没有有效主媒体")
    return (
        tuple(sorted(variants, key=lambda variant: variant.bandwidth, reverse=True)),
        tuple(audio), tuple(subtitles),
    )


def load_snapshot(source, client):
    if os.path.isdir(source):
        files = []
        with os.scandir(source) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                extension = os.path.splitext(entry.name)[1].lower()
                if extension == ".m4s" or entry.name.lower().startswith("_init"):
                    raise InputRejected("目录存在初始化依赖，当前不能猜测其关联")
                if extension in (".ts", ".mp4", ".mkv", ".aac", ".m4a"):
                    files.append(str(Path(entry.path).resolve()))
        if not files:
            raise InputRejected("目录没有当前支持的独立媒体文件")
        return InputSnapshot(
            str(Path(source).resolve()), "directory",
            directory_files=tuple(sorted(files, key=natural_order)),
            source=source,
        )
    uri = source_uri(source)
    text, final_uri = client.read_text(uri)
    lines = _lines(text)
    if any(line.startswith("#EXT-X-STREAM-INF:") for line in lines):
        parsed, final_uri = parse_with_source(text, final_uri, client, master=True)
        variants, audio, subtitles = parsed
        # 预览只确定主列表能力，不以第一条子列表作为全部选择的门槛。
        # 实际选择的子列表由正式任务准备阶段获取一次并冻结。
        return InputSnapshot(
            final_uri, "master", variants=variants,
            audio=audio, subtitles=subtitles, source=source,
        )
    media, final_uri = parse_with_source(text, final_uri, client)
    return InputSnapshot(
        final_uri, "media", media=media, source=source,
    )