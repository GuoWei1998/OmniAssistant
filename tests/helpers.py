import json

from omniassistant.contracts.messages import Message, ModelCapabilities, ModelResponse, ToolCall


class FakeProvider:
    def __init__(self, *responses, window=1_000_000):
        self.responses = iter(responses)
        self.requests = []
        self.window = window

    def capabilities(self, model):
        return ModelCapabilities(True, self.window)

    async def complete(self, request):
        self.requests.append(request)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(request)
        return response


class Approval:
    def __init__(self, allowed=True, on_request=None):
        self.allowed = allowed
        self.on_request = on_request
        self.requests = []

    async def approve(self, request):
        self.requests.append(request)
        if self.on_request:
            self.on_request(request)
        return self.allowed


class MemorySink:
    def __init__(self):
        self.events = []

    def append(self, event):
        self.events.append(event)


def call(name, arguments, call_id="call-1"):
    return ToolCall(call_id, name, json.dumps(arguments))


def response(*calls, text="", finish=None):
    return ModelResponse(
        Message("assistant", text, calls), finish or ("tool_calls" if calls else "stop")
    )
