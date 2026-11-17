"""The two accounts the `accounts` fixture configures, and signing in as one of them."""

OWNER = {"username": "owner.shivam", "password": "owner-password", "name": "Shivam"}
TESTER = {"username": "tester", "password": "tester-password", "name": "Priya"}


def login(client, who=OWNER):
    """Sign `client` in as `who` (OWNER or TESTER). Returns the response."""
    res = client.post(
        "/api/auth/login", json={"username": who["username"], "password": who["password"]}
    )
    assert res.status_code == 200, res.text
    return res


class ScriptedAgent:
    """Stands in for the agent model. Each call to `converse` answers with the next step:
    ("tool", {input}) for one tool call, a list of those for several in one step, an exception to
    raise, or a dict for raw message content with no tool call. Every request is kept, copied, in
    `requests`."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def converse(self, **kwargs):
        import copy

        self.requests.append(copy.deepcopy(kwargs))
        assert self.steps, "the agent was called more often than scripted"
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, dict):
            return {"output": {"message": {"content": [step]}}}
        calls = step if isinstance(step, list) else [step]
        n = len(self.requests)
        content = [
            {"toolUse": {"toolUseId": f"use{n}-{i}", "name": name, "input": data}}
            for i, (name, data) in enumerate(calls)
        ]
        return {"output": {"message": {"content": content}}}

    def tools(self, call: int = 0) -> list[str]:
        """The names of the tools offered in the call with this index."""
        return [t["toolSpec"]["name"] for t in self.requests[call]["toolConfig"]["tools"]]

    def choice(self, call: int = 0) -> dict:
        return self.requests[call]["toolConfig"]["toolChoice"]

    def text(self, call: int = 0) -> str:
        """The first message of the call: the question and its context."""
        return self.requests[call]["messages"][0]["content"][0]["text"]

    def results(self, call: int) -> list[str]:
        """The tool results the agent was shown in the call with this index."""
        last = self.requests[call]["messages"][-1]["content"]
        return [b["toolResult"]["content"][0]["text"] for b in last if "toolResult" in b]
