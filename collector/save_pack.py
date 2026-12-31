"""큰 파일 하나를 1.9GB 조각으로 받아 바로 올림. 끊기면 그 자리부터 이어 받음.
마지막까지 받아 크기가 맞을 때만 "이름.ok"(크기, sha256, 주소)를 남김. 합치기: cat 이름.part-* > 이름"""
import concurrent.futures
import hashlib
import os
import re
import subprocess
import sys
import time
import urllib.request

UA = {"User-Agent": "skill-archive-collector/1.0"}
PART = int(os.environ.get("PART", 1900 * 1024 ** 2))
UPLOAD = os.environ.get("UPLOAD", "gh release upload packs --clobber").split()


SLOW, WATCH = float(os.environ.get("SLOW", 8e6)), float(os.environ.get("WATCH", 45))      # 이보다 느리면(초당 바이트) 다른 서버로


LATER = float(os.environ.get("LATER", 1.5e6))     # 가장 빠른 서버도 이보다 느리면 이번에는 미룸 (끝내는 값 3)


class Slow(OSError):
    pass


def speed(url, start, seconds=5):
    """그 자리부터 잠깐 받아 본 속도(초당 바이트)."""
    n, began = 0, time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={**UA, "Range": f"bytes={start}-"}), timeout=10) as r:
            while time.time() - began < seconds and r.status in (200, 206):
                block = r.read(1 << 17)
                if not block:
                    break
                n += len(block)
    except OSError:
        return 0
    return n / max(time.time() - began, 0.01)


def fastest(servers, name, pos, size):
    """빠른 서버부터 줄 세움. 모두 너무 느리고 받을 것이 많이 남았으면 다음 실행으로 미룸."""
    big = size - pos > 300e6
    if size - pos < 20e6:
        return servers
    with concurrent.futures.ThreadPoolExecutor(4) as x:
        rows = sorted(zip(x.map(lambda u: speed(u, pos, 5 if big else 2), servers), servers), reverse=True)
    if big and rows[0][0] < LATER:
        print(f"미룸 {name}: 가장 빠른 서버도 {rows[0][0] / 1e6:.1f}MB/초", flush=True)
        raise SystemExit(3)
    return [u for _, u in rows]


def mirrors(url):
    """Kiwix 가 알려 주는 같은 파일의 다른 서버들과 원본 검증값."""
    if "download.kiwix.org" not in url:
        return [url], None
    try:
        with urllib.request.urlopen(urllib.request.Request(url + ".meta4", headers=UA), timeout=60) as r:
            text = r.read(1 << 20).decode("utf-8", "replace")
    except OSError:
        return [url], None
    sha = re.search(r'<hash type="sha-256">([0-9a-f]{64})</hash>', text)
    return re.findall(r"<url location[^>]*>(https://[^<]+)</url>", text) or [url], sha and sha[1]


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
    servers, want = mirrors(url)
    servers = fastest(servers, name, 0, size)
    turn, patience = 0, 6               # 느리다고 다시 재 보는 횟수
    sha, pos, part, fails, out = hashlib.sha256(), 0, 0, 0, None
    while pos < size:
        try:
            req = urllib.request.Request(servers[turn % len(servers)], headers={**UA, "Range": f"bytes={pos}-"})
            with urllib.request.urlopen(req, timeout=25) as r:
                if r.status != 206 and pos:
                    raise OSError("이어받기를 지원하지 않는 서버")
                if r.headers.get("Content-Range", f"/{size}").rsplit("/", 1)[1] != str(size):
                    raise SystemExit("받는 도중 원본이 바뀜")
                began, first = time.time(), pos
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
                        began, first = time.time(), pos
                    spent = time.time() - began
                    if patience and spent > WATCH:
                        if (pos - first) / spent < SLOW:
                            patience -= 1
                            raise Slow(f"느림({(pos - first) / spent / 1e6:.1f}MB/초)")
                        began, first = time.time(), pos
        except Slow as e:                   # 고장이 아니라 느릴 뿐이라 쉬지 않고 옮김
            print(f"{name} {pos / 1e6:,.0f}/{size / 1e6:,.0f}MB 에서 {e}, 가장 빠른 서버로 이어서", flush=True)
            servers, turn = fastest(servers, name, pos, size), 0
        except OSError as e:
            fails, turn = fails + 1, turn + 1
            print(f"{name} {pos / 1e6:,.0f}/{size / 1e6:,.0f}MB 에서 {e}, 이어서 다시", flush=True)
            if fails > 8:
                raise SystemExit(f"포기 {name}")
            time.sleep(5 * fails)
    if want and sha.hexdigest() != want:
        raise SystemExit(f"원본 검증값과 다름 {name}")
    with open(name + ".ok", "w") as f:
        f.write(f"{size} {sha.hexdigest()} {url}\n")
    upload(name + ".ok")
    print(f"저장 {name} {size / 1e6:,.0f}MB, 조각 {part}개", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
