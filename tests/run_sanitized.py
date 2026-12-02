#!/usr/bin/env python3
"""Per-test normal-output, AddressSanitizer and ThreadSanitizer harness."""
import argparse, glob, json, os, pathlib, subprocess, sys, tempfile
from collections import Counter
ROOT=pathlib.Path(__file__).resolve().parents[1]
THREAD_HINTS=("concurr","spawn","channel","future","mutex","atomic","parallel","pool")

def classify(out,err,rc):
    s=(out or "")+(err or "")
    if "ERROR: AddressSanitizer" in s or "heap-use-after-free" in s or "attempting double-free" in s: return "memory-error"
    if "LeakSanitizer" in s or "detected memory leaks" in s: return "leaking"
    if "WARNING: ThreadSanitizer" in s or "ThreadSanitizer: data race" in s: return "race"
    return "runtime-error" if rc else "clean"

def _expects_compile_error(path):
    first=path.read_text(encoding="utf-8").splitlines()[:1]
    return bool(first and first[0].strip()=="// EXPECT_COMPILE_ERROR")

def normal(path,timeout):
    expected=path.with_suffix(".expected")
    expects_error=_expects_compile_error(path)
    first=path.read_text(encoding="utf-8").splitlines()[:1]
    cmd=[sys.executable,str(path)] if first and first[0].startswith("#!") else [sys.executable,str(ROOT/"kol.py"),"run",str(path)]
    try: p=subprocess.run(cmd,cwd=ROOT,text=True,errors="replace",capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired: return {"status":"timeout","stdout":""}
    actual=p.stdout.strip()
    status=("expected-compile-error" if p.returncode and expects_error else
            "unexpected-compile-success" if not p.returncode and expects_error else
            "compile-or-runtime-error" if p.returncode else
            "output-mismatch" if expected.exists() and actual!=expected.read_text(encoding="utf-8").strip() else
            "pass" if expected.exists() else "no-expected-file")
    return {"status":status,"stdout":actual,"detail":p.stderr[-4000:]}

def sanitized(path,mode,timeout):
    first=path.read_text(encoding="utf-8").splitlines()[:1]
    if first and first[0].startswith("#!"):
        return {"status":"not-applicable-script","detail":"Python shebang test; not a Kol source file"}
    env=os.environ.copy()
    env["KOL_SANITIZE"]="thread" if mode=="thread" else "1"
    env.setdefault("ASAN_OPTIONS","detect_leaks=1:halt_on_error=0:exitcode=86")
    env.setdefault("TSAN_OPTIONS","halt_on_error=0:exitcode=87")
    with tempfile.TemporaryDirectory(prefix="kol-san-") as td:
        b=subprocess.run([sys.executable,str(ROOT/"kol.py"),"build",str(path)],cwd=td,env=env,text=True,errors="replace",capture_output=True,timeout=timeout)
        if b.returncode: return {"status":"expected-compile-error" if _expects_compile_error(path) else "compile-error","detail":(b.stdout+b.stderr)[-5000:]}
        try: p=subprocess.run([str(pathlib.Path(td)/path.stem)],cwd=td,env=env,text=True,errors="replace",capture_output=True,timeout=timeout)
        except subprocess.TimeoutExpired: return {"status":"timeout","detail":"sanitized execution timed out"}
        return {"status":classify(p.stdout,p.stderr,p.returncode),"exit":p.returncode,"stdout":p.stdout,"detail":p.stderr[-7000:]}

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode",choices=("address","thread","both"),default="address")
    ap.add_argument("--timeout",type=int,default=60)
    ap.add_argument("--output",default="tests/sanitized-results.json")
    a=ap.parse_args()
    pats=[ROOT/"tests"/"*.kol",ROOT/"tests"/"std"/"*.kol",ROOT/"tests"/"mem"/"*.kol"]
    files=sorted({pathlib.Path(f) for pat in pats for f in glob.glob(str(pat))})
    modes=("address","thread") if a.mode=="both" else (a.mode,)
    results=[]
    for mode in modes:
        chosen=files if mode=="address" else [p for p in files if any(h in p.name.lower() for h in THREAD_HINTS)]
        for i,path in enumerate(chosen,1):
            rel=str(path.relative_to(ROOT)); print(f"[{mode} {i}/{len(chosen)}] {rel}",flush=True)
            n=normal(path,a.timeout) if mode=="address" else None
            try: s=sanitized(path,mode,a.timeout)
            except subprocess.TimeoutExpired: s={"status":"build-timeout","detail":"sanitized build timed out"}
            results.append({"test":rel,"mode":mode,"normal":n,**s})
            print(f"  sanitizer={s['status']}"+(f", normal={n['status']}" if n else ""),flush=True)
    out=ROOT/a.output; out.parent.mkdir(parents=True,exist_ok=True); out.write_text(json.dumps(results,indent=2))
    for mode in modes:
        c=Counter(x["status"] for x in results if x["mode"]==mode)
        print(mode+": "+", ".join(f"{k}={v}" for k,v in sorted(c.items())))
    print("Detailed results:",out)
    return int(any(x["status"] not in ("clean","not-applicable-script","expected-compile-error") or (x.get("normal") and x["normal"]["status"] not in ("pass","no-expected-file","expected-compile-error")) for x in results))
if __name__=="__main__": raise SystemExit(main())
