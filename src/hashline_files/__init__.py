import hashlib
import os
import sys
import difflib
import argparse
from typing import List
from mcp.server.models import InitializationOptions
import mcp.types as types
from mcp.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

# --- Hashline Logic ---

def calculate_line_hash(line: str) -> str:
    """
    Calculates a 2-character hex hash for a line, whitespace-insensitive.
    """
    normalized = line.strip()
    if not normalized:
        return "00"
    # Using blake2b for speed and simplicity, taking first byte
    h = hashlib.blake2b(normalized.encode(), digest_size=1).hexdigest()
    return h

def tag_file_content(content: str) -> str:
    """
    Tags each line with LINE:HASH|content
    """
    lines = content.splitlines()
    tagged_lines = []
    for i, line in enumerate(lines, 1):
        h = calculate_line_hash(line)
        tagged_lines.append(f"{i}:{h}|{line}")
    return "\n".join(tagged_lines)

def apply_edits(old_lines: List[str], edits: List[dict]) -> tuple[List[str], str]:
    """
    Applies edits to lines and returns (new_lines, error_message).
    """
    current_anchors = {f"{i}:{calculate_line_hash(line)}": i-1 for i, line in enumerate(old_lines, 1)}
    new_lines = list(old_lines)
    
    for edit in edits:
        op, anchor, text = edit.get("op"), edit.get("anchor"), edit.get("text")
        if anchor not in current_anchors:
            return [], f"Error: Anchor {anchor} not found. File might have changed."
        
        idx = current_anchors[anchor]
        if op == "set_line":
            new_lines[idx] = text
        elif op == "insert_after":
            new_lines.insert(idx + 1, text)
        elif op == "replace_lines":
            end_anchor = edit.get("end_anchor")
            if not end_anchor or end_anchor not in current_anchors:
                return [], f"Error: End anchor {end_anchor} not found."
            end_idx = current_anchors[end_anchor]
            del new_lines[idx:end_idx+1]
            new_lines.insert(idx, text)
    
    return new_lines, ""

# --- MCP Server Setup ---

server = Server("hashline-files")

# Global mode variable
SERVER_MODE = "cli"

@server.list_tools()
async def handle_list_tools() -> List[types.Tool]:
    tools = [
        types.Tool(
            name="read_file",
            description=(
                "Read a file with Hashline tagging. Each line is prefixed with 'LINE:HASH|'. "
                "IMPORTANT: You MUST use these hashes as anchors when calling editing tools. "
                "The hashes are whitespace-insensitive, ensuring stability against reformatting."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file"},
                },
                "required": ["path"],
            },
        ),
    ]

    if SERVER_MODE == "ide":
        tools.append(
            types.Tool(
                name="edit_file_with_user_feedback",
                description=(
                    "PROPOSE changes to a file. This tool DOES NOT modify the file on disk. "
                    "It returns a unified diff that you MUST pass to the IDE's 'apply_diff' tool "
                    "so the user can review and confirm changes. "
                    "Use this for interactive pair programming in IDE."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file"},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "op": {
                                        "type": "string", 
                                        "enum": ["set_line", "replace_lines", "insert_after"],
                                        "description": "Operation type."
                                    },
                                    "anchor": {"type": "string", "description": "The 'LINE:HASH' anchor."},
                                    "end_anchor": {"type": "string", "description": "Required for 'replace_lines'."},
                                    "text": {"type": "string", "description": "New text content."},
                                },
                                "required": ["op", "anchor", "text"],
                            },
                        },
                    },
                    "required": ["path", "edits"],
                },
            )
        )
    else:  # cli mode
        tools.append(
            types.Tool(
                name="edit_file",
                description=(
                    "DIRECTLY edit a file and save changes to disk. "
                    "Use this ONLY in CLI/automated mode where user review is not possible. "
                    "Returns a unified diff of the applied changes."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file"},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "op": {
                                        "type": "string", 
                                        "enum": ["set_line", "replace_lines", "insert_after"],
                                        "description": "Operation type."
                                    },
                                    "anchor": {"type": "string", "description": "The 'LINE:HASH' anchor."},
                                    "end_anchor": {"type": "string", "description": "Required for 'replace_lines'."},
                                    "text": {"type": "string", "description": "New text content."},
                                },
                                "required": ["op", "anchor", "text"],
                            },
                        },
                    },
                    "required": ["path", "edits"],
                },
            )
        )
    
    return tools

@server.call_tool()
async def handle_call_tool(
    name: str, arguments: dict | None
) -> List[types.TextContent]:
    if not arguments:
        raise ValueError("Missing arguments")

    path = arguments.get("path")
    if not path:
        raise ValueError("Missing path")
    
    full_path = os.path.abspath(path)

    if name == "read_file":
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                content = f.read()
            tagged = tag_file_content(content)
            return [types.TextContent(type="text", text=tagged)]
        except Exception as e:
            return [types.TextContent(type="text", text=f"Error: {str(e)}")]

    elif name in ["edit_file", "edit_file_with_user_feedback"]:
        edits = arguments.get("edits", [])
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                old_content = f.read()
            
            old_lines = old_content.splitlines()
            new_lines, error = apply_edits(old_lines, edits)
            
            if error:
                return [types.TextContent(type="text", text=error)]

            if name == "edit_file":
                new_content = "\n".join(new_lines)
                if old_content.endswith("\n"):
                    new_content += "\n"
                
                with open(full_path, "w", encoding="utf-8") as f:
                    f.write(new_content)
                return [types.TextContent(type="text", text="Success")]
            else:
                # edit_file_with_user_feedback returns the diff for review
                diff = difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=path,
                    tofile=path + " (modified)",
                    lineterm=""
                )
                diff_text = "\n".join(diff)
                return [types.TextContent(type="text", text=diff_text)]

        except Exception as e:
            return [types.TextContent(type="text", text=f"Error: {str(e)}")]

    raise ValueError(f"Unknown tool: {name}")

async def run():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="hashline-files",
                server_version="0.1.1",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )

def main():
    global SERVER_MODE
    parser = argparse.ArgumentParser(description="Hashline Files MCP Server")
    parser.add_argument(
        "--mode", 
        choices=["ide", "cli"],
        default="cli",
        help="Server mode: 'ide' (interactive) or 'cli' (direct write). Default is 'cli'."
    )
    # Ignore unknown args to be compatible with uvx/mcp hosts
    args, _ = parser.parse_known_args()
    SERVER_MODE = args.mode

    import asyncio
    asyncio.run(run())

if __name__ == "__main__":
    main()
