"""Offline, single-user interview launcher. Uses only the bundled Python environment and SQLite."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import socket
import secrets
import tempfile
import sys
import threading
import time
import webbrowser

from sg_inventory import ROOT, offline_env

HOST = "127.0.0.1"
sys.path.insert(0,str(ROOT/"src"))


@contextmanager
def serve_test(path):
    """Disposable listener at a random loopback port for HTTP and browser tests."""
    import uvicorn
    from spendguard.app.studio import application
    server = uvicorn.Server(uvicorn.Config(application(path),host=HOST,port=0,log_level="error",
                                           access_log=False,proxy_headers=False))
    thread = threading.Thread(target=server.run,daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            if not thread.is_alive():
                raise RuntimeError("local server stopped")
            time.sleep(0.02)
        else:
            raise RuntimeError("startup timeout")
        yield f"http://{HOST}:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit=True
        thread.join(10)


def healthy(port,marker,model=False):
    conn=http.client.HTTPConnection(HOST,port,timeout=3)
    try:
        conn.request("GET","/api/studio/health")
        res=conn.getresponse()
        if res.status!=200:
            return False
        body=json.loads(res.read(4096))
        return (body.get("marker")==marker and body.get("assistant") is True and body.get("inspection") is True
                and body.get("workflow") is True and body.get("connected_ledger") is False
                and body.get("delivery") is True and body.get("assets_ready") is True
                and body.get("local_model_configured") is model
                and type(body.get("revision")) is int and body["revision"]>0
                and all(body.get("checks",{}).get(key) is True for key in
                        ("references","payments","cash","payable","budget")))
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return False
    finally:
        conn.close()


def preflight(folder, static, *, check=False):
    from spendguard.app.studio import Store, book, delivery, WorkspaceError
    missing = [key for key, ok in delivery.assets(static).items() if not ok]
    if missing:
        raise WorkspaceError("缺少资源或样表不匹配，请恢复仓库文件。模块 " + ", ".join(missing))
    path = folder / "company.sqlite"
    if path.resolve()!=path.absolute() or path.is_symlink():
        raise WorkspaceError("演示目录包含重定向，请检查本机目录。")
    if check and not path.exists():
        version, data = 1, book.build(())
    else:
        if not check:
            folder.mkdir(exist_ok=True, parents=True)
        version, data = Store(path,readonly=check).snapshot()
    if not all(book.checks(data).values()):
        raise WorkspaceError("核对失败，已保留数据。")
    return path, version, len(data["payments"])


def recover_copy(source, target):
    """Build and reopen a new database without reading or replacing the live SQLite file."""
    from spendguard.app.studio import Store, WorkspaceError, delivery
    if (source.suffix.lower()!=".json" or not source.is_file() or source.is_symlink()
            or not 0 < source.stat().st_size <= delivery.MAX_BYTES):
        raise WorkspaceError("请选择本机导出的 JSON 备份，最大 64 KB。")
    try:
        with source.open("rb") as handle:
            raw=handle.read(delivery.MAX_BYTES+1)
        if len(raw)>delivery.MAX_BYTES:
            raise ValueError
        request=delivery.Restore(revision=1,content=raw.decode("utf-8-sig"))
    except ValueError:
        raise WorkspaceError("请使用 UTF-8 编码的本机备份。") from None
    if target.resolve()!=target.absolute() or target.is_symlink():
        raise WorkspaceError("副本目录异常，已停止。")
    packet=delivery.decode(request.content)
    target.mkdir(parents=True,exist_ok=True)
    secret=secrets.token_bytes(32)
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        path=Path(tmp)/"company.sqlite"
        store=Store(path)
        preview=store.restore(request,secret)
        commit=request.model_copy(update={"ticket":preview["ticket"],"confirm":True})
        result=store.restore(commit,secret)
        _, data=Store(path,readonly=True).snapshot(result["revision"])
        if delivery.summary(data)!=preview["after"] or result["restored"]!=len(packet.changes):
            raise WorkspaceError("副本复核失败，未交付文件。")
        # Publish only after the read-only reopen succeeds. Never replace an existing file.
        folder=target/("copy-"+secrets.token_hex(8))
        folder.mkdir()
        output=folder/path.name
        path.rename(output)
    return output, preview["after"]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8056)
    parser.add_argument("--prepare",action="store_true",help="open interview readiness instead of dashboard")
    parser.add_argument("--no-open",action="store_true")
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--recover-copy",type=Path,metavar="FILE.json",help="restore to a fresh isolated copy and exit")
    mode.add_argument("--check",action="store_true",help="verify assets, data and storage, then exit")
    parser.add_argument("--local-model",default="",help="optional installed local model for contract reordering")
    args=parser.parse_args()
    if not 1024<=args.port<=65535:
        parser.error("Use a non-privileged port from 1024 to 65535")
    if args.local_model and not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._:-]{0,95}",args.local_model):
        parser.error("Expected a local model name")
    env=offline_env()
    env.pop("BROWSER",None)
    os.environ.clear()
    os.environ.update(env)
    if args.local_model:
        os.environ["SG_CONTRACT_LOCAL_MODEL"]=args.local_model
    try:
        import uvicorn
        import pymupdf  # Verify offline PDF support without opening a document.
        from spendguard.app.studio import application, MARKER, STATIC, WorkspaceError
    except (ImportError, OSError):
        sys.exit("本机运行环境不完整，请检查仓库虚拟环境与离线依赖。")

    url=f"http://{HOST}:{args.port}/interview"+("#delivery" if args.prepare else "")
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    if args.recover_copy:
        try:
            output, totals=recover_copy(args.recover_copy, ROOT/"build"/"interview-recovery")
        except WorkspaceError as exc:
            sys.exit(str(exc))
        except (OSError, RuntimeError):
            sys.exit("无法读取备份或写入独立副本，原演示企业未修改。")
        print(f"独立副本核验通过 · {totals['saved']} 组 · {totals['payments']} 笔 · {output.relative_to(ROOT)}")
        return
    if not args.check and healthy(args.port,MARKER,bool(args.local_model)):
        print("演示中心已运行，沿用已启动的配置。",url,flush=True)
        if not args.no_open:
            webbrowser.open(url)
        return
    if not args.check:
        with socket.socket() as probe:
            try:
                probe.bind((HOST,args.port))
            except OSError:
                sys.exit("端口不可用或演示版本、配置不符。请核对原启动窗口，或使用 --port 更换端口。")
    try:
        path, version, payments = preflight(ROOT/"build"/"interview-v1", STATIC, check=args.check)
    except WorkspaceError as exc:
        sys.exit(str(exc))
    except (OSError, RuntimeError):
        sys.exit("无法核对本机目录，请检查路径和权限。不会覆盖现有文件。")
    source = "首次启动将生成样本" if not path.exists() else "已有本机样本"
    print(f"自检通过 · {source} · 版本 {version} · 付款 {payments} 笔 · 无外部账本",flush=True)
    if args.check:
        return
    server=uvicorn.Server(uvicorn.Config(application(path),host=HOST,port=args.port,
                                          access_log=False,proxy_headers=False,log_level="warning"))
    def ready():
        while not server.started:
            time.sleep(0.05)
        if healthy(args.port,MARKER,bool(args.local_model)):
            print(f"{url}\n关闭此窗口或按 Ctrl+C 停止服务。",flush=True)
            if not args.no_open:
                webbrowser.open(url)
    threading.Thread(target=ready,daemon=True).start()
    server.run()


if __name__=="__main__":
    main()
