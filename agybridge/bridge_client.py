# -*- coding: utf-8 -*-
"""本地反重力桥接脚本（在你自己的电脑上运行）。

用途：轮询服务器上的任务队列，收到任务后调用本机原版 Antigravity
CLI（agy -p）执行，把文本结果回传。本脚本不接触任何 Google 令牌，
不修改 agy，只做任务搬运。

准备：
  1. 打开 https://pys.shoc.zin7.de/web/agybridge/ 下载
     agy_bridge_config.json，放到本脚本同一目录。
  2. 确认本机 agy 可用：agy --version
  3. 运行：python agy_bridge.py
     （可选 --once 只处理一个任务后退出；--test 只测本机 agy）

配置字段（agy_bridge_config.json）：
  server_url       队列地址
  token            桥接令牌
  poll_interval_s  轮询间隔秒（默认 5）
  agy_cmd          agy 命令（默认 "agy"，可写完整路径）
  workdir          agy 执行目录（空 = 脚本所在目录）
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


CONFIG = None  # 服务器下载版会在此处嵌入配置


def load_config():
    if CONFIG:
        cfg = dict(CONFIG)
    else:
        path = os.environ.get("AGY_BRIDGE_CONFIG") or os.path.join(HERE, "agy_bridge_config.json")
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    cfg.setdefault("poll_interval_s", 5)
    cfg.setdefault("agy_cmd", "agy")
    cfg.setdefault("workdir", "")
    return cfg


def api(cfg, path, payload=None):
    url = cfg["server_url"].rstrip("/") + path
    if cfg.get("panel_token"):
        url += ("&" if "?" in url else "?") + "token=" + cfg["panel_token"]
    data = None
    headers = {"X-Bridge-Token": cfg["token"]}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_agy(cfg):
    cmd = cfg["agy_cmd"]
    if isinstance(cmd, list):
        return cmd
    if os.path.sep in cmd or cmd.endswith(".exe"):
        return cmd
    found = shutil.which(cmd)
    if found:
        return found
    cands = []
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cands.append(os.path.join(la, "agy", "bin", "agy.exe"))
    cands.append(os.path.expanduser("~/.local/bin/agy"))
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def ensure_agy(cfg):
    found = resolve_agy(cfg)
    if found:
        cfg["agy_cmd"] = found
        return True
    print("agy not found; running official installer...")
    try:
        if os.name == "nt":
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            "irm https://antigravity.google/cli/install.ps1 | iex"], check=False)
        else:
            subprocess.run(["bash", "-c",
                            "curl -fsSL https://antigravity.google/cli/install.sh | bash"], check=False)
    except OSError as e:
        print("installer failed:", e)
        return False
    found = resolve_agy(cfg)
    if found:
        cfg["agy_cmd"] = found
        print("agy installed:", found)
        print("first run may need login: run agy once in a terminal and sign in.")
        return True
    print("agy still not found after install; open a new terminal and run: agy --version")
    return False


def run_agy(cfg, prompt, timeout_s):
    cmd = cfg["agy_cmd"]
    argv = (cmd if isinstance(cmd, list) else [cmd]) + ["-p", prompt]
    workdir = cfg["workdir"] or HERE
    start = time.time()
    try:
        proc = subprocess.run(argv, cwd=workdir, capture_output=True,
                              text=True, timeout=timeout_s)
        elapsed = time.time() - start
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode == 0 and out:
            return "done", out, err[-1000:], elapsed
        return "failed", out, (err or ("exit " + str(proc.returncode)))[-1000:], elapsed
    except subprocess.TimeoutExpired:
        return "failed", "", "timeout after %ds" % timeout_s, time.time() - start
    except OSError as e:
        return "failed", "", "cannot run agy: %s" % e, time.time() - start


def main():
    cfg = load_config()
    ensure_agy(cfg)
    if "--test" in sys.argv:
        status, out, err, elapsed = run_agy(cfg, "Reply with exactly: BRIDGE_OK", 120)
        print("status:", status, "elapsed: %.1fs" % elapsed)
        print(out or err)
        return
    print("agy bridge running. server:", cfg["server_url"], " (Ctrl+C to stop)")
    backoff = cfg["poll_interval_s"]
    while True:
        try:
            resp = api(cfg, "/api/next")
            backoff = cfg["poll_interval_s"]
            task = resp.get("task")
            if not task:
                if "--once" in sys.argv:
                    print("no pending task")
                    return
                time.sleep(cfg["poll_interval_s"])
                continue
            print("task", task["id"], ":", task["prompt"][:60].replace("\n", " "))
            status, out, err, elapsed = run_agy(cfg, task["prompt"], int(task["timeout_s"]))
            api(cfg, "/api/result", {"id": task["id"], "status": status,
                                     "output": out, "error": err,
                                     "elapsed_s": round(elapsed, 1)})
            print(" ->", status, "%.1fs" % elapsed)
            if "--once" in sys.argv:
                return
        except KeyboardInterrupt:
            print("stopped")
            return
        except (urllib.error.URLError, OSError, ValueError) as e:
            print("network error:", e, "- retry in %ds" % backoff)
            time.sleep(backoff)
            backoff = min(60, backoff * 2)


if __name__ == "__main__":
    main()
