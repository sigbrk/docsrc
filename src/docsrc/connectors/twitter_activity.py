"""Per-author X activity estimates. Inputs are settled window aggregates only."""
from __future__ import annotations

from datetime import datetime, timedelta
from math import exp, expm1, floor, log

from .base import ScheduleDefinition
from .twitter import TwitterAccount, TwitterSettings


def _hours(start: datetime, duration: float):
    """Split a span in hours at UTC hour boundaries, including across midnight."""
    position=start.timestamp()/3600
    while duration>0:
        hour=floor(position)
        span=min(duration,hour+1-position)
        yield hour%24,span
        position=hour+1
        duration-=span


def settle_page(window: dict, sample: dict) -> None:
    # Part of the same commit as the page cursor. An interrupted admission
    # leaves the sample in the frozen plan until that page settles.
    hours=window.setdefault("posting_hours",{})
    for hour,count in sample["hours"].items():
        hours[hour]=hours.get(hour,0)+count
    window["recent_posts"]=window.get("recent_posts",0)+sample["recent"]
    window["new_posts"]=window.get("new_posts",0)+sample["new"]
    if sample["capacity"] is not None:
        window.setdefault("capacity_sample",sample["capacity"])


def hourly_rates(model: dict, mean: float) -> list[float]:
    # Two hours of uniform prior per clock hour keep sparse observations
    # close to the author's mean. Smooth neighboring hours across midnight.
    rates=[(n+2*mean)/(h+2) for n,h in zip(model["posts"],model["exposure"],strict=True)]
    return [(rates[i-1]+2*rates[i]+rates[(i+1)%24])/4 for i in range(24)]


def learn(state: dict, window: dict, start: datetime, end: datetime) -> None:
    duration=(end-start).total_seconds()/3600
    if duration<=0:
        return
    if "capacity_sample" in window:
        sample=window["capacity_sample"]
        state["page_capacity"]=round(.75*state.get("page_capacity",sample)+.25*sample,2)
    # Weight time observed, not the number of polls. Carry a pre-upgrade
    # daily estimate as one day of neutral evidence, without inventing peaks.
    prior=state.get("rate_per_day")
    model=state.get("posting")
    if model is None:
        model={"posts":[(prior or 0)/24]*24,"exposure":[int(prior is not None)]*24}
    # Average exponential weight over the interval, so even a long
    # backfill has bounded influence and a week of new data can replace it.
    age=log(2)*duration/(7*24)
    decay=exp(-age)
    weight=-expm1(-age)/age
    days,tail=divmod(duration,24)
    covered=[days]*24
    for hour,span in _hours(start,tail):
        covered[hour]+=span
    counts=window.get("posting_hours",{})
    # An already-open pre-upgrade window may lack some hourly observations.
    unplaced=max(0,window.get("activity_count",0)-sum(counts.values()))
    exposure=[h*decay+weight*covered[i] for i,h in enumerate(model["exposure"])]
    posts=[n*decay+weight*(counts.get(str(i),0)+unplaced*covered[i]/duration)
           for i,n in enumerate(model["posts"])]
    mean=sum(posts)/max(1/12,sum(exposure))
    state["rate_per_day"]=round(24*mean,3)
    # An unusual cluster near the end of the window should affect the next
    # check quickly, without permanently raising the rate for this time of day.
    recent=window.get("recent_posts",0)
    span=min(duration,1)
    burst=model.get("burst",0)*exp(-duration/2)
    if recent>=2 and not window.get("initial_backfill"):
        rates=hourly_rates(model,(prior/24) if prior is not None else mean)
        expected=sum(rates[hour]*length for hour,length in _hours(end-timedelta(hours=span),span))
        excess=max(0,recent-expected)
        burst=max(burst,excess/max(1/12,span)*(1-exp(-span*2)))
    state["posting"]={"posts":[round(n,6) for n in posts],"exposure":[round(h,6) for h in exposure],
                      "burst":round(burst,4)}


def target(definition: ScheduleDefinition,config: TwitterSettings,account: TwitterAccount,
           state: dict) -> tuple[float,float]:
    capacity=state.get("page_capacity",min(config.page_size,definition.budget.items))
    percent=config.low_target_page_percent if account.tier=="low" else config.target_page_percent
    return capacity,max(1,capacity*percent/100)


def forecast(definition: ScheduleDefinition,config: TwitterSettings,account: TwitterAccount,
             state: dict,lo: int,hi: int) -> int:
    """Integrate expected posts forward, so a long sleep can cross a wake-up."""
    _,goal=target(definition,config,account,state)
    mean=(state.get("rate_per_day") or 0)/24
    model=state.get("posting")
    if not model or not state.get("last_completed_end"):
        return max(lo,min(hi,round(3600*goal/mean))) if mean else hi
    rates=hourly_rates(model,mean)
    elapsed=0
    for hour,span in _hours(datetime.fromisoformat(state["last_completed_end"]),hi/3600):
        rate=rates[hour]+model["burst"]*exp(-elapsed/2)
        if rate*span>=goal:
            return max(lo,min(hi,round((elapsed+goal/rate)*3600)))
        goal-=rate*span
        elapsed+=span
    return hi
