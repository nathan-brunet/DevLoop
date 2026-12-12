"""Conservative local accounting for reported Codex usage."""
from __future__ import annotations
from dataclasses import dataclass
from .models import CodexUsage

@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_agent_calls: int|None=None; max_input_tokens: int|None=None; max_output_tokens: int|None=None
    def __post_init__(self):
        if any(value is not None and value < 0 for value in (self.max_agent_calls,self.max_input_tokens,self.max_output_tokens)): raise ValueError("budget limits must be non-negative")

@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    agent_calls:int; input_tokens:int|None; cached_input_tokens:int|None; uncached_input_tokens:int|None; output_tokens:int|None; unknown_usage_calls:int

class BudgetManager:
    def __init__(self, limits:BudgetLimits, history:list[dict[str,object]]=[]) -> None:
        self.limits=limits; self._seen:set[str]=set(); self._rows:list[tuple[str,CodexUsage]]=[]
        for item in history:
            if isinstance(item,dict) and isinstance(item.get("logs"),str) and isinstance(item.get("usage"),dict): self.record(item["logs"],str(item.get("stage","agent")),item["usage"])
    def allowed(self)->str|None:
        snap=self.snapshot()
        if self.limits.max_agent_calls is not None and snap.agent_calls>=self.limits.max_agent_calls:return "max_agent_calls"
        if self.limits.max_input_tokens == 0:return "max_input_tokens"
        if self.limits.max_output_tokens == 0:return "max_output_tokens"
        if snap.unknown_usage_calls and (self.limits.max_input_tokens is not None or self.limits.max_output_tokens is not None): return "unknown_usage"
        if self.limits.max_input_tokens is not None and snap.input_tokens is not None and snap.input_tokens>=self.limits.max_input_tokens:return "max_input_tokens"
        if self.limits.max_output_tokens is not None and snap.output_tokens is not None and snap.output_tokens>=self.limits.max_output_tokens:return "max_output_tokens"
        return None
    def record(self,key:str,agent:str,usage:CodexUsage|dict[str,object])->None:
        if key in self._seen:return
        data=usage if isinstance(usage,CodexUsage) else CodexUsage(**{k:usage.get(k) for k in CodexUsage.__dataclass_fields__})
        values=tuple(getattr(data,key) for key in CodexUsage.__dataclass_fields__)
        if any(value is not None and (isinstance(value,bool) or not isinstance(value,int) or value<0) for value in values):
            raise ValueError("invalid reported token usage")
        if data.input_tokens is not None and data.cached_input_tokens is not None and data.cached_input_tokens>data.input_tokens:
            raise ValueError("cached input tokens exceed input tokens")
        self._seen.add(key)
        self._rows.append((agent,data))
    def snapshot(self)->BudgetSnapshot:
        def total(name:str):
            vals=[getattr(x,name) for _,x in self._rows]
            return sum(v for v in vals if isinstance(v,int)) if vals and all(isinstance(v,int) for v in vals) else None
        inp=total("input_tokens"); cache=total("cached_input_tokens"); out=total("output_tokens")
        return BudgetSnapshot(len(self._rows),inp,cache,(inp-cache if inp is not None and cache is not None else None),out,sum(1 for _,x in self._rows if x.input_tokens is None or x.output_tokens is None))
