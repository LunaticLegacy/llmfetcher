"""One name per tool: canonical inside Angelus, wire at the provider.

Angelus keeps exactly one spelling for a tool inside the process: the
*canonical* name, which for an MCP server is a dotted name such as
``mcp.wechat-devtools.simulator_screenshot``.  Provider APIs accept a narrower
alphabet for ``tools[].name`` — OpenAI and Anthropic both require
``[A-Za-z0-9_-]{1,64}`` — so the spelling on the wire has to differ from the
internal one.

Three layers, three owners:

canonical
    Owned by the tool owner (Angelus builds ``mcp.<server>.<tool>``).  Every
    durable artefact — context history, traces, tool registries — stores this
    spelling and nothing else.
wire
    Derived from the canonical name by :func:`encode_tool_name`.  The mapping
    is a pure function, so a session restored in a fresh process maps every
    tool to exactly the same wire name without persisting any table.
display
    Rendered by :func:`display_tool_name` for logs and UI.  It never reaches a
    provider and never takes part in a lookup.

:class:`ToolNameRegistry` is the authoritative index of the tools one agent
actually offers.  It validates at **registration** time — a name whose wire
spelling would exceed the provider limit, or that collides with an existing
wire name, is rejected when the tool is registered rather than when a request
is already in flight — and it keeps the two spellings reachable from each
other.  Because the encoding stays derivable it holds no persisted state and
never travels with a request.

That is what the earlier design got wrong: it threaded a request-local
``wire -> internal`` dictionary through the handlers, which let a model that
saw the internal spelling in the history and the wire spelling in the tool
list answer with a hybrid such as
``mcp__wechat-devtools.simulator_screenshot``.  The hybrid matched no key, was
passed through unchanged, and finally failed as ``Unknown tool``.

Stored history may still carry such a hybrid from those sessions.
:func:`encode_history_tool_name` repairs it on replay; canonical names never
go through that repair, because :func:`encode_tool_name` stays a pure,
injective function of the canonical name.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

__all__ = [
    "MAX_WIRE_NAME_LENGTH",
    "ToolNameRegistry",
    "decode_tool_name",
    "display_tool_name",
    "encode_history_tool_name",
    "encode_history_tool_names",
    "encode_tool_name",
    "encode_tool_schemas",
]

#: OpenAI rejects function names longer than this, Anthropic has the same
#: bound.  It is enforced locally so an over-long name fails loudly at
#: registration or request-build time instead of being silently truncated
#: (truncation would break the round trip).
MAX_WIRE_NAME_LENGTH = 64

#: Characters accepted in a tool name by the strictest supported provider.
_WIRE_ALPHABET = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789_.-"
)

#: Prefix of an escaped wire name.  Unreachable for a plain wire name, because
#: a plain name can never produce three consecutive underscores.
_ESCAPE_PREFIX = "___"

#: Separator that stands in for "." in a plain wire name.
_DOT_SEPARATOR = "__"

#: Canonical prefix Angelus gives every MCP tool.
_MCP_PREFIX = "mcp."


# ----------------------------------------------------------------------
# canonical <-> wire
# ----------------------------------------------------------------------


def _is_plain(name: str) -> bool:
    """Return whether *name* may use the readable plain encoding."""
    if not name:
        return False
    if any(character not in _WIRE_ALPHABET for character in name):
        return False
    # ``__`` is the separator marker itself, and ``._`` / ``_.`` would make the
    # dot replacement ambiguous to invert, so such names must be escaped.
    return "__" not in name and "._" not in name and "_." not in name


def _wire_spelling(name: str) -> str:
    """Return the provider-safe spelling of *name*, ignoring the length limit.

    The result is a pure function of the name: plain names only swap ``.`` for
    ``__``, everything else becomes ``___`` followed by the UTF-8 hex of the
    name.  No state, no request, no table.
    """
    if _is_plain(name):
        return name.replace(".", _DOT_SEPARATOR)
    return _ESCAPE_PREFIX + name.encode("utf-8").hex()


def encode_tool_name(name: str) -> str:
    """Translate a canonical tool name into its provider wire spelling.

    Args:
        name: Canonical (registry) tool name, as used everywhere in-process.

    Returns:
        A provider-safe wire name made only of ``[A-Za-z0-9_-]`` and at most
        ``MAX_WIRE_NAME_LENGTH`` characters.  The empty string stays empty.

    Raises:
        ValueError: The encoded name would exceed ``MAX_WIRE_NAME_LENGTH``.
    """
    if not name:
        return ""
    wire = _wire_spelling(name)
    if len(wire) > MAX_WIRE_NAME_LENGTH:
        raise ValueError(
            f"tool name {name!r} encodes to a {len(wire)}-character wire name, "
            f"which exceeds the {MAX_WIRE_NAME_LENGTH}-character provider limit; "
            "shorten the tool name"
        )
    return wire


def encode_history_tool_name(name: str) -> str:
    """Encode one tool-call name replayed from stored history.

    History is the only place a *legacy* spelling can still appear: sessions
    written while the request-local mapping was in force stored wire-ish
    hybrids such as ``mcp__wechat-devtools.simulator_screenshot`` as if they
    were canonical names, and escaping one of those doubles its length.  A
    name that cannot be encoded as written is re-derived from the canonical
    name the hybrid stands for.

    Tool schemas never take this path.  They come from
    :class:`ToolNameRegistry`, which rejects an unencodable name while the
    tool is being registered, so the schema and registry spellings keep the
    injective mapping that :func:`encode_tool_name` guarantees.
    """
    try:
        return encode_tool_name(name)
    except ValueError:
        repaired = _wire_spelling(decode_tool_name(name))
        if len(repaired) <= MAX_WIRE_NAME_LENGTH:
            return repaired
        raise


def _separators_normalized(text: str) -> str:
    """Collapse both dot spellings so a mixed-separator reply still matches."""
    return text.replace(_DOT_SEPARATOR, ".")


def _decode_escaped_name(wire: str) -> Optional[str]:
    """Return the canonical name of an escaped wire name, or ``None``."""
    if len(wire) > MAX_WIRE_NAME_LENGTH:
        # Longer than anything this module ever emits, so it is not ours.
        return None
    try:
        name = bytes.fromhex(wire[len(_ESCAPE_PREFIX):]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    if _wire_spelling(name) != wire:
        return None
    return name


def decode_tool_name(wire: str) -> str:
    """Translate a provider wire tool name back into its canonical spelling.

    A name the model rewrote by mixing the two separators (for example
    ``mcp__wechat-devtools.simulator_screenshot``) still resolves to the
    canonical name, because the round trip is compared with the separators
    normalised.  Anything that is not a spelling this module produces is
    returned unchanged, so the registry lookup decides validity.

    Args:
        wire: Tool name as reported by the provider.

    Returns:
        The canonical tool name, or *wire* unchanged when it is not decodable.
    """
    if not wire:
        return ""
    if wire.startswith(_ESCAPE_PREFIX):
        escaped = _decode_escaped_name(wire)
        if escaped is not None:
            return escaped
    candidate = wire.replace(_DOT_SEPARATOR, ".")
    round_trip = _wire_spelling(candidate)
    if _separators_normalized(round_trip) == _separators_normalized(wire):
        return candidate
    return wire


def display_tool_name(canonical: str) -> str:
    """Return the human-facing ``server / tool`` label for a canonical name.

    MCP tools are named ``mcp.<server>.<tool>``; the label drops the transport
    prefix because people read the server and the tool.  Names that do not
    follow that shape are already readable and pass through unchanged.
    """
    if canonical.startswith(_MCP_PREFIX):
        parts = canonical.split(".")
        if len(parts) == 3 and parts[1] and parts[2]:
            return f"{parts[1]} / {parts[2]}"
    return canonical


# ----------------------------------------------------------------------
# Registry
# ----------------------------------------------------------------------


class ToolNameRegistry:
    """Authoritative canonical <-> wire index for the tools of one agent.

    The index is an in-memory cache of a pure function, not a source of truth
    that has to be persisted: registering the same canonical names always
    yields the same wire names, and a name the registry does not know is still
    translated consistently by :func:`encode_tool_name` /
    :func:`decode_tool_name`.
    """

    def __init__(self) -> None:
        self._wire_of: dict[str, str] = {}
        self._canonical_of: dict[str, str] = {}

    def register(self, canonical: str) -> str:
        """Register one canonical tool name and return its wire spelling.

        Args:
            canonical: Canonical tool name as the tool owner spells it.

        Returns:
            The provider-safe wire spelling of *canonical*.

        Raises:
            ValueError: The wire spelling exceeds ``MAX_WIRE_NAME_LENGTH``, or
                a different canonical name already owns that wire spelling.
        """
        wire = encode_tool_name(canonical)
        owner = self._canonical_of.get(wire)
        if owner is not None and owner != canonical:
            raise ValueError(
                f"tool names {owner!r} and {canonical!r} both encode to the wire "
                f"name {wire!r}; rename one of them"
            )
        self._wire_of[canonical] = wire
        self._canonical_of[wire] = canonical
        return wire

    def unregister(self, canonical: str) -> bool:
        """Forget one registered tool.

        Returns:
            ``True`` if the tool was registered, ``False`` otherwise.
        """
        wire = self._wire_of.pop(canonical, None)
        if wire is None:
            return False
        if self._canonical_of.get(wire) == canonical:
            del self._canonical_of[wire]
        return True

    def wire(self, canonical: str) -> str:
        """Return the wire spelling of *canonical*.

        A registered name answers from the index; any other name is derived
        with the same pure function, so an unregistered tool still travels
        under a consistent spelling.

        Raises:
            ValueError: The name cannot be encoded within the provider limit.
        """
        registered = self._wire_of.get(canonical)
        if registered is not None:
            return registered
        return encode_tool_name(canonical)

    def canonical(self, name: str) -> str:
        """Return the canonical spelling of *name*.

        Accepts a canonical name, a wire name this registry handed out, or a
        legacy mixed-separator spelling.  Anything else is returned unchanged,
        so the caller's ``Unknown tool`` gate stays the only authority on which
        tools exist.
        """
        if name in self._wire_of:
            return name
        owner = self._canonical_of.get(name)
        return owner if owner is not None else decode_tool_name(name)

    def display(self, name: str) -> str:
        """Return the human-facing label for a canonical or wire name."""
        return display_tool_name(self.canonical(name))

    def clear(self) -> None:
        """Forget every registered tool."""
        self._wire_of.clear()
        self._canonical_of.clear()

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and (name in self._wire_of or name in self._canonical_of)

    def __len__(self) -> int:
        return len(self._wire_of)


# ----------------------------------------------------------------------
# Boundary helpers
# ----------------------------------------------------------------------


def encode_tool_schemas(
    schemas: Optional[Sequence[Any]],
    *,
    nested: bool = False,
) -> Optional[list[Any]]:
    """Return *schemas* with every tool name replaced by its wire spelling.

    Args:
        schemas: Provider-shaped tool schemas, or ``None``/empty.
        nested: ``True`` for the OpenAI ``{"function": {"name": ...}}`` shape,
            ``False`` for the flat ``{"name": ...}`` shape used by Anthropic,
            the Responses API and the local backends.

    Returns:
        A new list of schemas with encoded names, or the input unchanged when
        it is empty.
    """
    if not schemas:
        return schemas
    encoded: list[Any] = []
    for schema in schemas:
        if not isinstance(schema, Mapping):
            encoded.append(schema)
            continue
        if nested:
            function = schema.get("function")
            if not isinstance(function, Mapping) or not isinstance(function.get("name"), str):
                encoded.append(schema)
                continue
            encoded.append(
                {**schema, "function": {**function, "name": encode_tool_name(function["name"])}}
            )
            continue
        name = schema.get("name")
        if not isinstance(name, str):
            encoded.append(schema)
            continue
        encoded.append({**schema, "name": encode_tool_name(name)})
    return encoded


def encode_history_tool_names(messages: Sequence[Mapping[str, Any]]) -> list[Any]:
    """Return *messages* with every assistant ``tool_calls[].name`` encoded.

    Provider-neutral history carries canonical names, so the history and the
    tool schemas must go through the same codec: the model then sees exactly
    one spelling of a tool in both places.

    Args:
        messages: Provider-neutral request messages.

    Returns:
        A new message list; messages without tool calls are passed through.
    """
    encoded: list[Any] = []
    for message in messages:
        calls = message.get("tool_calls") if isinstance(message, Mapping) else None
        if not calls or isinstance(calls, (str, bytes)) or not isinstance(calls, Sequence):
            encoded.append(message)
            continue
        encoded.append(
            {
                **message,
                "tool_calls": [
                    {**call, "name": encode_history_tool_name(str(call.get("name") or ""))}
                    if isinstance(call, Mapping)
                    else call
                    for call in calls
                ],
            }
        )
    return encoded
