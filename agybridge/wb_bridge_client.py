# WorkBuddy bridge (Windows, single .py, stdlib only).
# Official WorkBuddy Code CLI headless mode; per-task model via --model.
# Remote control: Muse can send CMD tasks (update/restart/status/
# set-default-model/pause/resume). Self-update: checks the server copy
# every 10 minutes and restarts itself when a newer VERSION appears.
import hashlib, json, os, random, re, shutil, subprocess, sys, threading, time, urllib.request

VERSION = "3.2"
CONFIG = None
BASE = os.path.join(os.path.expanduser("~"), "wb-tasks")
STATE = {"default_model": "", "paused": False}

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
    for name in ("codebuddy", "cbc"):
        p = shutil.which(name)
        if p:
            return p
    npm = shutil.which("npm")
    if npm:
        try:
            prefix = subprocess.run([npm, "prefix", "-g"], stdout=subprocess.PIPE,
                                    timeout=30).stdout.decode().strip()
            for cand in (os.path.join(prefix, "codebuddy.cmd"),
                         os.path.join(prefix, "codebuddy"),
                         os.path.join(prefix, "cbc.cmd")):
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
    print("未检测到 codebuddy，自动安装中...")
    r = subprocess.run([npm, "i", "-g", "@tencent-ai/codebuddy-code"])
    if r.returncode != 0:
        print("自动安装失败，请手动运行：npm i -g @tencent-ai/codebuddy-code")
        return None
    cli = find_cli()
    if cli:
        print("安装完成：", cli)
    return cli

def self_update():
    try:
        req = urllib.request.Request(_url("/api/wb-bridge.py"))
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

def parse_model(prompt):
    m = re.match(r"\s*MODEL:\s*([^\s]+)\s*\n", prompt)
    if m:
        return m.group(1), prompt[m.end():]
    return STATE["default_model"], prompt

def run_task(cli, prompt, model, timeout_s):
    cmd = [cli, "-p", "-y", "--output-format", "text"]
    if model:
        cmd += ["--model", model]
    cmd += ["完成下面的任务，只输出最终结果正文，不要输出思考过程或解释。"]
    proc = subprocess.run(cmd, input=prompt.encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout_s, cwd=BASE)
    out = proc.stdout.decode("utf-8", "replace").strip()
    err = proc.stderr.decode("utf-8", "replace").strip()
    if "Authentication required" in (out + err):
        raise RuntimeError("AUTH_REQUIRED: codebuddy 未登录，请在终端运行 codebuddy 后执行 /login")
    if proc.returncode != 0 or not out:
        raise RuntimeError("codebuddy rc=%s %s" % (proc.returncode, (err or out)[:300]))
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
        return "bridge %s | cli %s | %s | default_model=%s paused=%s" % (
            VERSION, cli, ver, STATE["default_model"] or "(cli default)", STATE["paused"])
    if low.startswith("set-default-model"):
        STATE["default_model"] = cmd.split(None, 1)[1].strip() if len(cmd.split(None, 1)) > 1 else ""
        return "default_model=" + (STATE["default_model"] or "(cli default)")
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
    print("WorkBuddy 桥", VERSION, "已启动，CLI:", cli)
    print("若提示未登录：另开终端运行 codebuddy，执行 /login 完成登录。")
    last_update_check = 0
    sem = threading.Semaphore(3)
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
                model, body = parse_model(prompt)
                print("领取任务", tid, "模型:", model or "默认", "执行中...", flush=True)
                out = run_task(cli, body, model, timeout_s); err = ""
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
            d = _call("/api/wb-next")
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
