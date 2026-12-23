from strands.models.model import Model


class ScriptedModel(Model):
    """Plays back fixed turns: a string is final text, a (tool_name, input) tuple is a tool call."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.tool_names: list[str] = []
        self.messages: list = []

    def update_config(self, **_):
        pass

    def get_config(self):
        return {}

    def structured_output(self, *_, **__):
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **_):
        import json

        self.tool_names = [t["name"] for t in tool_specs or []]
        self.messages = list(messages)
        turn = self.turns.pop(0)
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(turn, str):
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": turn}}}
            stop = "end_turn"
        else:
            name, args = turn
            yield {
                "contentBlockStart": {
                    "start": {"toolUse": {"name": name, "toolUseId": f"t{len(self.turns)}"}}
                }
            }
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
            stop = "tool_use"
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": stop}}
