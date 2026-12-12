# ZCode bridge (Windows, single .py, stdlib only).
# Uses the ZCode CLI headless mode (--prompt --json --mode plan).
# Model is whatever is selected in ZCode (select GLM-5.4 + Start Plan first).
# Remote control: CMD tasks (update/restart/status/pause/resume).
# Self-update: checks the server copy every 10 minutes.
import json, os, re, shutil, subprocess, sys, tempfile, threading, time, urllib.request

VERSION = "1.5"
CONFIG = None
BASE = os.path.join(os.path.expanduser("~"), "zc-tasks")
STATE = {"paused": False}

def _url(path):
    url = CONFIG["server_url"].rstrip("/") + path
    if CONFIG.get("panel_token"):
        url += ("&" if "?" in url else "?") + "token=" + CONFIG["panel_token"]
    return url

def _call(path, payload=None, timeout=30):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(_url(path), data=data, headers={
        "X-Bridge-Token": CONFIG["token"],
        "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def find_cli():
    p = shutil.which("zcode")
    if p:
        return p
    npm = shutil.which("npm")
    if npm:
        try:
            prefix = subprocess.run([npm, "prefix", "-g"], stdout=subprocess.PIPE,
                                    timeout=30).stdout.decode().strip()
            for cand in (os.path.join(prefix, "zcode.cmd"),
                         os.path.join(prefix, "zcode")):
                if os.path.exists(cand):
                    return cand
        except Exception:
            pass
    return None

def ensure_cli():
    cli = find_cli()
    if cli:
        return cli
    npm = shutil.which("npm")
    if not npm:
        print("未检测到 Node.js/npm，请先安装 Node.js LTS：https://nodejs.org")
        return None
    print("未检测到 zcode 命令，自动安装 zcode-app-cli 中...")
    r = subprocess.run([npm, "i", "-g", "zcode-app-cli"])
    if r.returncode != 0:
        print("自动安装失败，请手动运行：npm i -g zcode-app-cli")
        return None
    cli = find_cli()
    if cli:
        print("安装完成：", cli)
    return cli

def self_update():
    try:
        req = urllib.request.Request(_url("/api/zc-bridge.py"))
        body = urllib.request.urlopen(req, timeout=30).read().decode("utf-8")
        m = re.search(r'VERSION\s*=\s*"([^"]+)"', body)
        if not m or m.group(1) == VERSION:
            return False
        print("发现新版", m.group(1), "，自更新并重启...")
        me = os.path.abspath(__file__)
        with open(me + ".new", "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(me + ".new", me)
        os.execv(sys.executable, [sys.executable, me])
        return True
    except Exception as e:
        print("自更新检查失败:", e)
        return False

def extract_text(raw):
    raw = raw.strip()
    try:
        d = json.loads(raw)
    except Exception:
        return raw
    def walk(x):
        if isinstance(x, dict):
            for k in ("result", "output", "text", "content", "message"):
                v = x.get(k)
                if isinstance(v, str) and v.strip():
                    return v
                if isinstance(v, (dict, list)):
                    r = walk(v)
                    if r:
                        return r
            for v in x.values():
                r = walk(v)
                if r:
                    return r
        elif isinstance(x, list):
            for v in x:
                r = walk(v)
                if r:
                    return r
        return ""
    return walk(d) or raw

def run_task(cli, prompt, timeout_s):
    model = "account:zai-start-plan/GLM-5.4"
    lines = prompt.splitlines()
    if lines and lines[0].startswith("MODEL:"):
        model = lines[0][6:].strip()
        prompt = chr(10).join(lines[1:])
    fd, path = tempfile.mkstemp(suffix=".md", prefix="zc-task-", dir=BASE)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prompt)
    try:
        cmd = [cli, "--prompt", "完成附件中的任务，只输出最终结果正文，不要输出思考过程或解释。",
               "--attach", path, "--json", "--mode", "build",
               "--cwd", BASE, "--no-color"]
        if model:
            cmd += ["--model", model]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout_s, cwd=BASE)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    raw_out = proc.stdout.decode("utf-8", "replace")
    out = extract_text(raw_out)
    err = proc.stderr.decode("utf-8", "replace").strip()
    blob = (out + err).lower()
    if proc.returncode != 0 and ("authentication required" in blob or "not logged in" in blob or "please sign in" in blob or "unauthorized" in blob or "401" in blob):
        raise RuntimeError("AUTH_REQUIRED raw: " + (err or raw_out)[:500])
    if "quota" in blob or "额度" in blob or "429" in blob:
        raise RuntimeError("QUOTA raw: " + (err or raw_out)[:500])
    if proc.returncode != 0 or not out:
        raise RuntimeError("zcode rc=%s stdout=%s stderr=%s" % (proc.returncode, raw_out[:400], err[:200]))
    return out

def handle_cmd(cli, prompt):
    cmd = prompt[4:].strip()
    low = cmd.lower()
    if low == "update":
        return "updated" if self_update() else "already latest " + VERSION
    if low == "restart":
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])
    if low == "status":
        ver = ""
        try:
            ver = subprocess.run([cli, "--version"], stdout=subprocess.PIPE,
                                 timeout=30).stdout.decode("utf-8", "replace").strip()
        except Exception as e:
            ver = "version check failed: " + str(e)
        return "zc bridge %s | cli %s | %s | paused=%s" % (VERSION, cli, ver, STATE["paused"])
    if low == "pause":
        STATE["paused"] = True; return "paused"
    if low == "resume":
        STATE["paused"] = False; return "resumed"
    return "unknown cmd: " + cmd

def main():
    os.makedirs(BASE, exist_ok=True)
    cli = ensure_cli()
    if not cli:
        sys.exit(1)
    print("ZCode 桥", VERSION, "已启动，CLI:", cli)
    print("模型由任务 MODEL 行指定，未指定时用 ZCode 已配置的默认模型。")
    last_update_check = 0
    sem = threading.Semaphore(2)
    def worker(task):
        tid = task["id"]; timeout_s = int(task.get("timeout_s") or 1800)
        prompt = task["prompt"]
        t0 = time.time()
        try:
            if prompt.startswith("CMD:"):
                out = handle_cmd(cli, prompt); err = ""
            elif STATE["paused"]:
                out = ""; err = "bridge paused"
            else:
                print("领取任务", tid, "执行中...", flush=True)
                out = run_task(cli, prompt, timeout_s); err = ""
                with open(os.path.join(BASE, tid + ".md"), "w", encoding="utf-8") as f:
                    f.write(out)
        except Exception as e:
            out = ""; err = str(e)[:500]
            print("任务", tid, "失败:", err, flush=True)
        elapsed = round(time.time() - t0, 1)
        try:
            _call("/api/result", {"id": tid,
                                  "status": "done" if out else "failed",
                                  "output": out, "error": err,
                                  "elapsed_s": elapsed})
            if out:
                print("任务", tid, "完成，已回传，字数", len(out), flush=True)
        except Exception as e:
            print("回传失败:", e, flush=True)
        finally:
            sem.release()
    while True:
        if time.time() - last_update_check > 600:
            last_update_check = time.time()
            self_update()
        if not sem.acquire(blocking=False):
            time.sleep(2); continue
        try:
            d = _call("/api/zc-next")
        except Exception as e:
            sem.release()
            print("队列连接失败，20 秒后重试:", e); time.sleep(20); continue
        task = d.get("task")
        if not task:
            sem.release(); time.sleep(3); continue
        threading.Thread(target=worker, args=(task,), daemon=True).start()

if __name__ == "__main__":
    if not CONFIG:
        print("配置缺失：请从队列页面重新下载脚本。"); sys.exit(1)
    main()
