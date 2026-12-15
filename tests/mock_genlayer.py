"""Lightweight in-memory GenVM shim for local unit testing of GenLayer contracts."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sys
import types
from typing import Any, Callable


class UserError(Exception):
    """Mirrors `gl.vm.UserError`."""


class Address:
    """Minimal EVM-style address wrapper matching GenLayer `Address` semantics."""

    def __init__(self, value: str | bytes):
        if isinstance(value, bytes):
            if len(value) != 20:
                raise UserError("Address bytes must be 20 bytes")
            raw = "0x" + value.hex()
        elif isinstance(value, str):
            raw = value.strip()
            if not re.fullmatch(r"0x[a-fA-F0-9]{40}", raw):
                raise UserError(f"Invalid address: {value}")
        else:
            raise UserError("Invalid address type")
        self._hex = raw.lower()

    def __str__(self) -> str:
        return self._hex

    def __repr__(self) -> str:
        return f"Address({self._hex!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Address):
            return self._hex == other._hex
        return False

    def __hash__(self) -> int:
        return hash(self._hex)


class u256(int):
    """Unsigned 256-bit integer matching GenVM arithmetic."""

    def __new__(cls, value: int | str = 0):
        iv = int(value)
        if iv < 0 or iv >= 2**256:
            raise OverflowError("u256 out of range")
        return super().__new__(cls, iv)

    def __add__(self, other: int) -> "u256":
        return u256(int(self) + int(other))

    def __sub__(self, other: int) -> "u256":
        return u256(int(self) - int(other))

    def __mul__(self, other: int) -> "u256":
        return u256(int(self) * int(other))

    def __floordiv__(self, other: int) -> "u256":
        return u256(int(self) // int(other))


class TreeMap(dict):
    """Persistent mapping proxy shim."""


def allow_storage(cls):
    return cls


@dataclass
class _WebResponse:
    status: int
    body: bytes
    headers: dict


class _ContractProxy:
    def __init__(self, env: "MockGenLayerEnv", target: Address):
        self._env = env
        self._target = target

    def emit_transfer(self, value: u256, on: str = "finalized") -> None:
        self._env.emitted_transfers.append(
            {"recipient": str(self._target), "value": int(value), "on": on}
        )


class MockGenLayerEnv:
    """Configurable local mock runtime for `genlayer` contract unit tests."""

    def __init__(self):
        self.sender_address = Address("0x1111111111111111111111111111111111111111")
        self.value = u256(0)
        self.web_responses: dict[str, Any] = {}
        self.llm_responses: list[Any] = []
        self.llm_prompts: list[str] = []
        self.comparative_calls: list[dict[str, Any]] = []
        self.non_comparative_calls: list[dict[str, Any]] = []
        self.strict_calls: list[Any] = []
        self.emitted_transfers: list[dict[str, Any]] = []
        self.now_ts: int = 1_800_000_000

    def reset_call_logs(self) -> None:
        self.llm_prompts.clear()
        self.comparative_calls.clear()
        self.non_comparative_calls.clear()
        self.strict_calls.clear()
        self.emitted_transfers.clear()

    def set_web(self, url: str, status: int = 200, body: str | bytes = b"{}", headers=None):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.web_responses[url] = _WebResponse(status=status, body=raw, headers=headers or {})

    def set_web_error(self, url: str, exc: Exception):
        self.web_responses[url] = exc

    def push_llm_json(self, payload: dict | str):
        self.llm_responses.append(
            payload if isinstance(payload, str) else json.dumps(payload)
        )


def install_mock_genlayer() -> MockGenLayerEnv:
    """Install a fresh `genlayer` module hierarchy into `sys.modules`."""
    env = MockGenLayerEnv()

    mod = types.ModuleType("genlayer")

    class _ContractBase:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__(**kwargs)

    class _PublicWrite:
        def __call__(self, fn):
            return fn

        @staticmethod
        def payable(fn):
            return fn

    class _Public:
        write = _PublicWrite()

        @staticmethod
        def view(fn):
            return fn

    class _Message:
        @property
        def sender_address(self) -> Address:
            return env.sender_address

        @property
        def value(self) -> u256:
            return env.value

    class _Web:
        @staticmethod
        def get(url: str, headers: dict | None = None) -> _WebResponse:
            if url not in env.web_responses:
                raise RuntimeError(f"Unmocked URL: {url}")
            item = env.web_responses[url]
            if isinstance(item, Exception):
                raise item
            return item

    class _Nondet:
        web = _Web()

        @staticmethod
        def exec_prompt(prompt: str, response_format: str = "text") -> str:
            env.llm_prompts.append(prompt)
            if not env.llm_responses:
                raise RuntimeError("No mock LLM responses queued")
            nxt = env.llm_responses.pop(0)
            return nxt(prompt) if callable(nxt) else str(nxt)

    class _EqPrinciple:
        @staticmethod
        def strict_eq(fn: Callable[[], Any]) -> Any:
            res = fn()
            env.strict_calls.append(res)
            return res

        @staticmethod
        def prompt_comparative(fn: Callable[[], str], principle: str) -> str:
            res = fn()
            env.comparative_calls.append({"result": res, "principle": principle})
            return res

        @staticmethod
        def prompt_non_comparative(
            fn: Callable[[], str], task: str, criteria: str
        ) -> str:
            inp = fn()
            env.non_comparative_calls.append(
                {"input": inp, "task": task, "criteria": criteria}
            )
            if not env.llm_responses:
                raise RuntimeError("No mock LLM responses queued for non_comparative")
            nxt = env.llm_responses.pop(0)
            return nxt(inp, task, criteria) if callable(nxt) else str(nxt)

    class _VM:
        UserError = UserError

    class _GL:
        Contract = _ContractBase
        public = _Public()
        message = _Message()
        nondet = _Nondet()
        eq_principle = _EqPrinciple()
        vm = _VM()

        @staticmethod
        def get_contract_at(address: Address) -> _ContractProxy:
            return _ContractProxy(env, address)

    # Ensure TreeMap fields declared via type annotations are initialized cleanly
    orig_init = _ContractBase.__init__

    def _auto_treemap_init(self):
        for cls in type(self).__mro__:
            for attr, ann in getattr(cls, "__annotations__", {}).items():
                if not hasattr(self, attr) and "TreeMap" in str(ann):
                    setattr(self, attr, TreeMap())

    # Attach helper used in Contract.__new__ so annotations work even if __init__ doesn't set them
    def _contract_new(cls, *args, **kwargs):
        inst = object.__new__(cls)
        _auto_treemap_init(inst)
        return inst

    _ContractBase.__new__ = staticmethod(_contract_new)

    mod.gl = _GL
    mod.Address = Address
    mod.u256 = u256
    mod.TreeMap = TreeMap
    mod.allow_storage = allow_storage
    mod.__all__ = ["gl", "Address", "u256", "TreeMap", "allow_storage"]

    sys.modules["genlayer"] = mod
    return env
