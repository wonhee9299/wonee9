"""큰 파일 하나를 1.9GB 조각으로 받아 바로 올림. 끊기면 그 자리부터 이어 받음.
마지막까지 받아 크기가 맞을 때만 "이름.ok"(크기, sha256, 주소)를 남김. 합치기: cat 이름.part-* > 이름"""
import hashlib
import os
import subprocess
import sys
import time
import urllib.request

UA = {"User-Agent": "skill-archive-collector/1.0"}
PART = int(os.environ.get("PART", 1900 * 1024 ** 2))
UPLOAD = os.environ.get("UPLOAD", "gh release upload packs --clobber").split()


def upload(path):
    for wait in (10, 30, 0):
        if subprocess.run([*UPLOAD, path], stdin=subprocess.DEVNULL).returncode == 0:
            os.remove(path)
            return
        time.sleep(wait)
    raise SystemExit(f"올리기 실패 {path}")


def main(name, url):
    for wait in (5, 20, 60, None):      # 첫 접속도 실패하면 다시
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA, method="HEAD"), timeout=60) as r:
                size = int(r.headers["Content-Length"])
            break
        except OSError as e:
            if wait is None:
                raise SystemExit(f"접속 실패 {name}: {e}")
            time.sleep(wait)
    sha, pos, part, fails, out = hashlib.sha256(), 0, 0, 0, None
    while pos < size:
        try:
            req = urllib.request.Request(url, headers={**UA, "Range": f"bytes={pos}-"})
            with urllib.request.urlopen(req, timeout=60) as r:
                if r.status != 206 and pos:
                    raise OSError("이어받기를 지원하지 않는 서버")
                if r.headers.get("Content-Range", f"/{size}").rsplit("/", 1)[1] != str(size):
                    raise SystemExit("받는 도중 원본이 바뀜")
                while pos < size:
                    if out is None:
                        path = f"{name}.part-{chr(97 + part // 26)}{chr(97 + part % 26)}"
                        out = open(path, "wb")
                    block = r.read(min(1 << 20, PART - out.tell(), size - pos))
                    if not block:
                        raise OSError("끊김")
                    out.write(block)
                    sha.update(block)
                    pos, fails = pos + len(block), 0
                    if out.tell() == PART or pos == size:
                        out.close()
                        out = None
                        part += 1
                        upload(path)
        except OSError as e:
            fails += 1
            print(f"{name} {pos / 1e6:,.0f}/{size / 1e6:,.0f}MB 에서 {e}, 이어서 다시", flush=True)
            if fails > 8:
                raise SystemExit(f"포기 {name}")
            time.sleep(5 * fails)
    with open(name + ".ok", "w") as f:
        f.write(f"{size} {sha.hexdigest()} {url}\n")
    upload(name + ".ok")
    print(f"저장 {name} {size / 1e6:,.0f}MB, 조각 {part}개", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
