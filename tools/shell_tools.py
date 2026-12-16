"""
TODO: build a REAL sandbox for shell.
The sandbox SHOULD be:
- Cross-platform
- Thread safe
- Separate the sandbox to ANOTHER module...?
"""
import os
import re
import shlex
import subprocess
from typing import Any, Callable, Dict, List, Optional

from ..execution import current_execution_controller
from ..llm_types import Tool, ToolSchema, ToolParameter
from .process_runtime import attach_process_tree, close_process_tree, popen_platform_kwargs, terminate_process_tree


def _kill_process_group(process: subprocess.Popen) -> None:
    """Terminate a shell command and descendants when possible."""
    terminate_process_tree(process)


def create_shell_tools(
    allowed_commands: Optional[List[str]] = None,
    max_timeout: float = 60.0,
    sandbox_cwd: Optional[str] = None,
    register_process: Optional[Callable[[subprocess.Popen], None]] = None,
    unregister_process: Optional[Callable[[subprocess.Popen], None]] = None,
    force_stop_event: Any = None,
) -> List[Tool]:
    """Create shell execution tool with security controls.

    Args:
        allowed_commands: Whitelist of allowed command prefixes (e.g., ["ls", "cat", "grep"]).
                         If None, uses blacklist approach (less secure).
        max_timeout: Maximum allowed timeout in seconds (default: 60).
        sandbox_cwd: Restrict execution to this directory (prevents path traversal).

    Returns:
        List containing the shell tool.
    """

    # Default blacklist for dangerous operations
    DANGEROUS_PATTERNS = [
        "rm -rf /", "rm -rf /*", "> /dev/sda",
        ":(){ :|:& };:",  # fork bomb
        "chmod 777 /", "chown -R",
        "dd if=", "mkfs", "fdisk",
        "wget.*\\|.*sh", "curl.*\\|.*bash",  # pipe to shell
        "/etc/passwd", "/etc/shadow",
        "sudo ", "su ",
    ]
    if os.name == "nt":
        DANGEROUS_PATTERNS.extend([
            "del /s", "erase /s", "rmdir /s", "rd /s", "format ",
            "diskpart", "cipher /w", "reg delete", "bcdedit",
            "takeown ", "icacls ", "powershell -encodedcommand",
        ])

    def _shell(command: str, timeout: float = 30.0, cwd: Optional[str] = None) -> str:
        timeout = min(timeout, max_timeout)
        requested_cwd = cwd
        controller = current_execution_controller()

        def force_stopped() -> bool:
            return (
                (controller is not None and controller.force_stopped.is_set())
                or (force_stop_event is not None and force_stop_event.is_set())
            )

        # Validate working directory
        if sandbox_cwd:
            real_sandbox = os.path.realpath(sandbox_cwd)
            if requested_cwd:
                real_requested = os.path.realpath(requested_cwd)
                try:
                    inside_sandbox = os.path.commonpath([real_sandbox, real_requested]) == real_sandbox
                except ValueError:
                    inside_sandbox = False
                if not inside_sandbox:
                    return f"Error: working directory must be within sandbox ({sandbox_cwd})"
                exec_cwd = real_requested
            else:
                exec_cwd = real_sandbox
        else:
            exec_cwd = requested_cwd

        # Security check 1: Blacklist validation
        stripped = command.strip().lower()
        for pattern in DANGEROUS_PATTERNS:
            if pattern.lower() in stripped:
                return f"Error: dangerous command blocked (pattern: {pattern!r})"

        # Security check 2: Whitelist validation (if configured)
        if allowed_commands:
            separator_pattern = r"\s*(?:&&|\|\||[|;\n])\s*"
            if os.name == "nt":
                separator_pattern = r"\s*(?:&&|\|\||[|;&\n])\s*"
            command_segments = [
                segment.strip()
                for segment in re.split(separator_pattern, command)
                if segment.strip()
            ]
            if not command_segments:
                return "Error: empty command"

            for segment in command_segments:
                try:
                    cmd_parts = shlex.split(segment, posix=os.name != "nt")
                except ValueError as exc:
                    return f"Error: invalid shell syntax: {exc}"
                while cmd_parts and "=" in cmd_parts[0] and not cmd_parts[0].startswith("="):
                    cmd_parts.pop(0)
                if not cmd_parts:
                    continue
                base_cmd = os.path.basename(cmd_parts[0].strip('"\'')).lower()
                allowed = {str(item).lower() for item in allowed_commands}
                if not any(base_cmd == item or base_cmd.removesuffix(".exe") == item.removesuffix(".exe") for item in allowed):
                    return f"Error: command '{base_cmd}' not in allowed list: {allowed_commands}"

        if force_stopped():
            return "Error: command force-stopped before execution"

        proc = None
        unregister_canceller: Callable[[], None] | None = None
        try:
            popen_options = popen_platform_kwargs()
            if os.name == "nt":
                popen_options["executable"] = os.environ.get("ComSpec")
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=True,
                text=True,
                cwd=exec_cwd,
                **popen_options,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if key not in ["SSH_AUTH_SOCK", "GPG_AGENT_INFO"]
                },
            )
            attach_process_tree(proc)
            if register_process:
                register_process(proc)
            if controller is not None:
                unregister_canceller = controller.register_force_canceller(
                    lambda _request: _kill_process_group(proc)
                )
            if force_stopped():
                _kill_process_group(proc)
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if proc is not None:
                _kill_process_group(proc)
                proc.communicate()
            return f"Error: command timed out after {timeout} seconds"
        except Exception as exc:
            return f"Error: {exc}"
        finally:
            if unregister_canceller is not None:
                unregister_canceller()
            if proc is not None and unregister_process:
                unregister_process(proc)
            if proc is not None:
                close_process_tree(proc)

        if force_stopped():
            return "Error: command force-stopped during execution"

        lines: List[str] = []
        if stdout:
            lines.append("[stdout]\n" + stdout.rstrip("\n"))
        if stderr:
            lines.append("[stderr]\n" + stderr.rstrip("\n"))
        if proc.returncode != 0:
            lines.append(f"[exit code] {proc.returncode}")

        return "\n".join(lines) if lines else "(no output)"

    return [
        Tool(
            name="shell",
            description=(
                "Execute a shell command and return stdout, stderr, and exit code. "
                "Security restrictions apply: dangerous commands are blocked, "
                "execution time is limited, and working directory may be restricted."
            ),
            schemas=ToolSchema(
                properties=[
                    ToolParameter(name="command", type="string", description="The shell command to execute.", required=True),
                    ToolParameter(name="timeout", type="number", description=f"Maximum execution time in seconds (1-{max_timeout}).", default=30.0, required=False),
                    ToolParameter(name="cwd", type="string", description="Optional working directory (may be restricted by security policy).", required=False),
                ],
            ),
            handler=_shell,
        ),
    ]
