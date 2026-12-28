"""One bounded VM operation for an explicitly authorized relay and its receipt."""
import json
import re
import sys
import time

import dispatch
import delivery
import proactive


def execute(fp, *, local=False):
    result = dict(ok=False, completed=False, event_id=fp, retry_allowed=False,
                  target=None, receipt=None)
    try:
        if not isinstance(fp,str) or not re.fullmatch("[0-9a-f]{32}",fp):
            raise delivery.Rejected("invalid_fp")
        with dispatch.transaction() as (states,cfg,roles):
            owner,p = delivery._owner_auth(states,cfg,roles,fp,time.time())
            resolved = proactive.plan_for(p,cfg)
            if not resolved:
                raise delivery.Rejected("owner_instruction_mismatch")
            plan,_ = resolved
            job=p.get("local_relay") or {}
            if local and (job.get("fp")!=fp or job.get("chat")!=plan["chat"]
                          or job["until"]<=time.time() or not proactive.local_allowed(cfg,plan)):
                raise delivery.Rejected("local_relay_disabled")
            if job and not local:
                raise delivery.Rejected("local_relay_claimed")
        # No shared UI lock around the two transactions. Each click checks the
        # owner event afresh. A new owner question must survive both steps.
        target = result["target"] = delivery.deliver_proactive(
            plan["chat"],plan["reply"],auth_fp=fp,extra=plan["then"])
        if not (target.get("ok") and target.get("completed") and target.get("auth_fp")==fp):
            result.update(result="target_not_confirmed")
            return result
        receipt = result["receipt"] = delivery.deliver(owner,"已发给「"+plan["chat"]+"」了。",fp)
        confirmed = bool(receipt.get("ok") and receipt.get("completed") and receipt.get("event_id")==fp)
        result.update(ok=confirmed, completed=confirmed,
                      result="confirmed" if confirmed else "target_confirmed_receipt_unconfirmed")
    except delivery.Rejected as exc:
        result.update(result=str(exc))
    except Exception as exc:
        result.update(result="unconfirmed",reason=type(exc).__name__)
    return result


def local_worker(fp):
    started=time.monotonic()
    result=execute(fp,local=True)
    with dispatch.transaction() as (states,cfg,_):
        p=(states.get(cfg.get("owner"),{}).get("pending") or {})
        job=p.get("local_relay")
        if job and job["fp"]==fp:
            job["until"]=0
    dispatch.log("delivery.jsonl",action="local_relay_result",event_id=fp,
                 elapsed=round(time.monotonic()-started,3),result=result["result"])
    return result


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--local":
        result=local_worker(sys.argv[2])
    else:
        result=execute(sys.argv[1] if len(sys.argv)==2 else None)
    print(json.dumps(result,ensure_ascii=False))
    sys.exit(0 if result["ok"] else 1)
