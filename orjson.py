"""orjson 兼容垫片：orjson 在 Android 上没有可用 wheel，这里用标准库 json 顶替。

只实现 musicdl qqutils 实际用到的两个接口：
- dumps(obj) -> bytes（orjson 返回 bytes，调用方再 .decode()）
- loads(s)  -> 对象

签名相关的序列化采用紧凑分隔符、非 ASCII 不转义，尽量贴近 orjson 输出。
"""
import json as _json


def dumps(obj, *args, **kwargs):
    return _json.dumps(
        obj, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def loads(s, *args, **kwargs):
    if isinstance(s, bytes):
        s = s.decode("utf-8")
    return _json.loads(s)
