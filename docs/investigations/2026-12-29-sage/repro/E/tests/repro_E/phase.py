"""Was the HUB (the Mini) awake all through? Its sweep loop is sleep(60) + work, so tick times drift slowly. If the Mini had slept, the phase would jump."""
import contextlib, io
with contextlib.redirect_stdout(io.StringIO()):
    from pairs import ev, CT
prev=None
print("event CT | second-of-minute | ticks since previous event at 60.0x s | implied tick length")
rows=[]
for k,t in ev:
    s=t.timestamp()
    if prev:
        d=s-prev; n=round(d/60.03); rows.append((t,k,d,n,d/n if n else 0, d-60*n))
    prev=s
for t,k,d,n,L,ex in rows:
    print(t.astimezone(CT).strftime("%m-%d %H:%M:%S"),k,f"{t.second+t.microsecond/1e6:6.2f}",f"{n:5d}",f"{L:.4f}",f"excess {ex:7.2f}s")
