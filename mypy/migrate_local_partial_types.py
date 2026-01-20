"""Tool to help migrate codebases to --local-partial-types.

This tool automates adding type annotations to variables that require
explicit annotations when using --local-partial-types.

Usage:
    # Step 1: Run mypy without --local-partial-types to capture inferred types
    mypy --export-inferred-types=types.json <files>
    
    # Step 2: Run mypy with --local-partial-types to find what needs annotation
    mypy --local-partial-types --export-annotation-errors=errors.json <files>
    
    # Step 3: Apply the migration
    python -m mypy.migrate_local_partial_types types.json errors.json

Or run all steps automatically:
    python -m mypy.migrate_local_partial_types --auto <files>
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from mypy.main import process_options
from mypy.modulefinder import BuildSource


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate codebase to --local-partial-types by adding type annotations"
    )
    parser.add_argument(
        "types_json",
        nargs="?",
        help="JSON file with inferred types from mypy run without --local-partial-types",
    )
    parser.add_argument(
        "errors_json",
        nargs="?",
        help="JSON file with annotation errors from mypy run with --local-partial-types",
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Automatically run mypy twice and apply migration",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be changed without modifying files",
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="Files to check (required when using --auto)",
    )

    args = parser.parse_args()

    if args.auto:
        if not args.files:
            parser.error("--auto requires files to be specified")
        run_auto_migration(args.files, args.dry_run)
    else:
        if not args.types_json or not args.errors_json:
            parser.error("types_json and errors_json are required unless using --auto")
        apply_migration(args.types_json, args.errors_json, args.dry_run)


def run_auto_migration(files: list[str], dry_run: bool) -> None:
    """Automatically run mypy twice and apply the migration."""
    print("Step 1: Running mypy without --local-partial-types to capture inferred types...")
    types_json = ".mypy_migration_types.json"
    result1 = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--export-inferred-types",
            types_json,
        ]
        + files,
        capture_output=True,
        text=True,
    )
    if result1.returncode not in (0, 2):  # 2 is errors but ok, 1 is other errors
        print(f"Warning: mypy run failed with return code {result1.returncode}")
        print(result1.stderr)

    print("Step 2: Running mypy with --local-partial-types to find annotation errors...")
    errors_json = ".mypy_migration_errors.json"
    result2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--local-partial-types",
            "--export-annotation-errors",
            errors_json,
        ]
        + files,
        capture_output=True,
        text=True,
    )
    if result2.returncode not in (0, 2):
        print(f"Warning: mypy run failed with return code {result2.returncode}")
        print(result2.stderr)

    print("Step 3: Applying migration...")
    apply_migration(types_json, errors_json, dry_run)

    # Cleanup
    for json_file in (types_json, errors_json):
        if os.path.exists(json_file):
            os.remove(json_file)


def apply_migration(types_json: str, errors_json: str, dry_run: bool) -> None:
    """Apply migration based on exported types and errors."""
    # Load the JSON files
    with open(types_json) as f:
        types_data = json.load(f)

    with open(errors_json) as f:
        errors_data = json.load(f)

    # Match variables needing annotations with their inferred types
    matches = match_variables(types_data, errors_data)

    if not matches:
        print("No variables need annotation.")
        return

    print(f"Found {len(matches)} variables that need type annotations:")
    for match in matches:
        file_path = match["file"]
        var_name = match["name"]
        var_type = match["type"]
        line = match["line"]
        print(f"  {file_path}:{line} - {var_name}: {var_type}")

    if dry_run:
        print("\n[DRY RUN] Would add annotations to the above variables.")
        return

    # Apply annotations to files
    apply_annotations(matches)


def match_variables(types_data: dict[str, Any], errors_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Match variables needing annotations with their inferred types."""
    matches = []

    # Build a lookup by fullname, file, and location
    types_by_location: dict[tuple[str, str, int], dict[str, Any]] = {}
    for var_data in types_data.get("variables", []):
        key = (
            var_data["fullname"],
            var_data["file"],
            var_data["line"],
        )
        types_by_location[key] = var_data

    # Match errors with types
    for error_data in errors_data.get("annotation_errors", []):
        key = (
            error_data.get("fullname", ""),
            error_data["file"],
            error_data["line"],
        )
        if key in types_by_location:
            var_type_data = types_by_location[key]
            matches.append({
                "file": error_data["file"],
                "name": error_data["name"],
                "fullname": error_data.get("fullname", ""),
                "line": error_data["line"],
                "column": error_data.get("column", 0),
                "type": var_type_data["type"],
                "type_str": var_type_data.get("type_str", "Any"),
            })

    return matches


def apply_annotations(matches: list[dict[str, Any]]) -> None:
    """Add type annotations to source files."""
    # Group by file
    by_file: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    for match in matches:
        by_file[match["file"]].append(match)

    for file_path, vars_in_file in by_file.items():
        # Sort by line number (descending) so we can insert from bottom to top
        vars_in_file.sort(key=lambda x: (x["line"], -x["column"]), reverse=True)

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            # Track imports we need to add
            imports_to_add: set[str] = set()

            # Apply annotations
            for var_data in vars_in_file:
                line_idx = var_data["line"] - 1  # Convert to 0-based
                if line_idx < 0 or line_idx >= len(lines):
                    continue

                line = lines[line_idx]
                var_name = var_data["name"]
                type_str = var_data["type_str"]

                # Find the variable assignment
                # This is a simplified version - we'll need to parse the AST properly
                # for more complex cases
                if f"{var_name} = " in line or f"{var_name}:" in line:
                    # Extract imports needed for the type
                    imports = extract_imports_from_type(type_str)
                    imports_to_add.update(imports)

                    # Add annotation
                    new_line = add_annotation_to_line(line, var_name, type_str)
                    if new_line:
                        lines[line_idx] = new_line
                        print(f"Added annotation: {file_path}:{var_data['line']} - {var_name}: {type_str}")

            # Add imports at the top of the file
            if imports_to_add:
                add_imports(lines, imports_to_add)
                print(f"Added imports to {file_path}: {', '.join(sorted(imports_to_add))}")

            # Write back
            with open(file_path, "w", encoding="utf-8") as f:
                f.writelines(lines)

        except Exception as e:
            print(f"Error processing {file_path}: {e}", file=sys.stderr)


def extract_imports_from_type(type_str: str) -> set[str]:
    """Extract required imports from a type string."""
    # This is simplified - would need proper parsing for complex cases
    imports: set[str] = set()
    
    # Common patterns
    if "List[" in type_str or "list[" in type_str.lower():
        imports.add("from typing import List" if "List[" in type_str else None)
    if "Dict[" in type_str or "dict[" in type_str.lower():
        imports.add("from typing import Dict" if "Dict[" in type_str else None)
    if "Union[" in type_str or "|" in type_str:
        imports.add("from typing import Union")
    if "Optional[" in type_str:
        imports.add("from typing import Optional")
    if "Tuple[" in type_str:
        imports.add("from typing import Tuple")
    
    return {imp for imp in imports if imp}


def add_annotation_to_line(line: str, var_name: str, type_str: str) -> str | None:
    """Add type annotation to a variable assignment line."""
    # Handle simple assignments: x = ...
    if f"{var_name} = " in line:
        # Check if already has annotation
        if f"{var_name}:" in line:
            return None
        # Add annotation before =
        return line.replace(f"{var_name} =", f"{var_name}: {type_str} =", 1)
    
    # Handle class attributes that might already have : but no type
    if f"{var_name}:" in line and ":" in line.split(f"{var_name}:")[1].split("=")[0]:
        # Already has some annotation
        return None
    
    return None


def add_imports(lines: list[str], imports: set[str]) -> None:
    """Add import statements after existing imports."""
    # Find where to insert (after last import or __future__ imports)
    insert_idx = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("from __future__") or stripped.startswith("import ") or stripped.startswith("from "):
            insert_idx = i + 1
    
    # Add imports
    for imp in sorted(imports):
        if imp:  # Filter out None
            lines.insert(insert_idx, f"{imp}\n")
            insert_idx += 1


if __name__ == "__main__":
    main()
