"""Shared in-memory token observations for Codex accounting tests."""


class CodexUsageFixture:
    def usage(self, input_tokens=20, cached=5, write=0, output=3, total=None):
        if total is None:
            total = input_tokens + output
        return {"input_tokens": input_tokens, "cached_input_tokens": cached,
                "cache_write_input_tokens": write, "output_tokens": output, "total_tokens": total}
