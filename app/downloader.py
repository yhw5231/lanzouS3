"""Download Lanzou parts directly, verify them, and merge on the client."""
import argparse
import hashlib
import json
import os
import re
import shutil
import uuid
from contextlib import ExitStack
from pathlib import Path

import httpx

from .downloads import FORMAT


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest()


def validate_manifest(item):
    if (not isinstance(item, dict) or item.get("format") != FORMAT
            or type(item.get("size")) is not int or item["size"] < 0
            or any(not isinstance(item.get(key), str) for key in ("key", "bucket", "etag", "modified"))):
        raise ValueError("不是有效的蓝奏云网关下载清单")
    offset = 0
    parts = item.get("parts", [])
    if not isinstance(parts, list) or not parts or item.get("part_count") != len(parts):
        raise ValueError("下载清单的分卷数量不匹配")
    for number, part in enumerate(parts, 1):
        if (not isinstance(part, dict) or part.get("number") != number or part.get("offset") != offset
                or type(part.get("size")) is not int or part["size"] < 0
                or not isinstance(part.get("resolve_url"), str)
                or not isinstance(part.get("md5"), str)
                or not re.fullmatch(r"(?:[a-fA-F0-9]{32})?", part["md5"])):
            raise ValueError("下载清单的分卷信息无效")
        offset += part["size"]
    if offset != item["size"]:
        raise ValueError("下载清单的总大小不匹配")


def download_file(source, output=None, *, overwrite=False, retries=3, metadata_client=None, file_client=None, progress=print):
    with ExitStack() as stack:
        control = metadata_client or stack.enter_context(httpx.Client(timeout=60))
        # Separate clients prevent gateway credentials/cookies from reaching the CDN.
        remote = file_client or stack.enter_context(httpx.Client(timeout=httpx.Timeout(60, read=120), follow_redirects=True))
        if str(source).startswith(("http://", "https://")):
            response = control.get(str(source))
            response.raise_for_status()
            item = response.json()
        else:
            item = json.loads(Path(source).read_text(encoding="utf-8"))
        validate_manifest(item)
        name = item["key"].replace("\\", "/").rsplit("/", 1)[-1]
        output = Path(output or (name if name not in ("", ".", "..") else "download"))
        if output.exists() and not overwrite:
            raise FileExistsError(f"目标文件已存在：{output}（需要覆盖时使用 --overwrite）")
        output.parent.mkdir(parents=True, exist_ok=True)
        work = output.with_name(output.name + ".lanzou-parts")
        work.mkdir(exist_ok=True)
        identity = {key: item.get(key) for key in ("bucket", "key", "modified", "etag", "size")}
        identity["parts"] = [{key: part[key] for key in ("number", "size", "md5")} for part in item["parts"]]
        state = work / "manifest.json"
        if state.exists() and json.loads(state.read_text(encoding="utf-8")) != identity:
            raise ValueError("暂存目录属于另一版本的文件；请使用其他输出名称或移走暂存目录")
        state.write_text(json.dumps(identity, ensure_ascii=False), encoding="utf-8")
        local_parts = []
        for part in item["parts"]:
            target = work / f"{part['number']:06d}.part"
            local_parts.append(target)
            if target.is_file() and target.stat().st_size == part["size"] and (not part["md5"] or digest(target) == part["md5"]):
                progress(f"复用已校验分卷 {part['number']}/{len(item['parts'])}")
                continue
            temporary = target.with_suffix(".partial")
            for attempt in range(max(1, retries)):
                try:
                    response = control.get(part["resolve_url"])
                    response.raise_for_status()
                    direct = response.json()
                    if not isinstance(direct, dict) or any(direct.get(key) != part[key] for key in ("number", "size", "md5")):
                        raise ValueError("文件版本已变化，拒绝合并不匹配的分卷")
                    headers = {key: value for key, value in direct.get("headers", {}).items() if key.lower() in ("referer", "user-agent")}
                    headers["Accept-Encoding"] = "identity"
                    count, md5 = 0, hashlib.md5()
                    with remote.stream("GET", direct["url"], headers=headers, follow_redirects=True) as body:
                        body.raise_for_status()
                        if body.status_code != 200 or body.headers.get("content-encoding", "identity").lower() != "identity":
                            raise ValueError("蓝奏云未返回原始完整分卷")
                        with temporary.open("wb") as stream:
                            for block in body.iter_bytes(65536):
                                count += len(block)
                                if count > part["size"]:
                                    raise ValueError("分卷大小超出清单记录")
                                md5.update(block)
                                stream.write(block)
                    if count != part["size"] or (part["md5"] and md5.hexdigest() != part["md5"]):
                        raise ValueError("分卷大小或 MD5 校验失败")
                    os.replace(temporary, target)
                    progress(f"已下载并校验分卷 {part['number']}/{len(item['parts'])}")
                    break
                except (httpx.HTTPError, ValueError, OSError):
                    temporary.unlink(missing_ok=True)
                    if attempt + 1 >= max(1, retries):
                        raise
        merged = output.with_name(output.name + ".merge-" + uuid.uuid4().hex + ".tmp")
        try:
            with merged.open("xb") as target:
                for part in local_parts:
                    with part.open("rb") as stream:
                        shutil.copyfileobj(stream, target, 1024 * 1024)
            if merged.stat().st_size != item["size"]:
                raise ValueError("合并后的文件大小不正确")
            if re.fullmatch(r"[a-fA-F0-9]{32}", item.get("etag", "")) and digest(merged) != item["etag"].lower():
                raise ValueError("完整文件 MD5 校验失败")
            if overwrite:
                os.replace(merged, output)
            elif os.name == "nt":
                # Windows rename fails if the destination exists, and works on
                # filesystems such as exFAT that cannot create hard links.
                os.rename(merged, output)
            else:
                os.link(merged, output)
        finally:
            merged.unlink(missing_ok=True)
        for part in local_parts:
            part.unlink(missing_ok=True)
        state.unlink(missing_ok=True)
        try:
            work.rmdir()
        except OSError:
            pass
        return output


def main():
    parser = argparse.ArgumentParser(description="直连蓝奏云下载分卷，在本地校验并合并；重新运行可续传已完成分卷。")
    parser.add_argument("manifest", help="后台复制的下载清单地址，或已保存的清单 JSON 文件")
    parser.add_argument("-o", "--output")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--retries", type=int, default=3)
    args = parser.parse_args()
    try:
        result = download_file(args.manifest, args.output, overwrite=args.overwrite, retries=args.retries)
    except (httpx.HTTPError, ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"下载失败：{exc}\n已完成分卷会保留，重新运行相同命令可继续。\n")
    print(f"下载完成：{result}")


if __name__ == "__main__":
    main()
