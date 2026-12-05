from bast import Model, field


class Memo(Model):
    """A short note that an owner or admin approves."""

    text: str = field(max_length=200)
    approved: bool = field(read_only=True, default=False)
    author_id: str | None = field(read_only=True, default=None)
    organization_id: int  # added by the organizations feature; declared so code can read it

    class Meta:
        expose = ["list", "get"]  # memos are written by the WriteMemo action
        tools = ["list", "get"]  # and these two are served on the tool door too
