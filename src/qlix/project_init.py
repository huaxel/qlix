"""Create a local BI-as-code starter without consulting any Qlik configuration."""

from pathlib import Path

# Write the manifest last: it references both of the other files.
_STARTER = {
    "load.qvs": """// Synthetic data only. No external files or connections.
SampleData:
LOAD * INLINE [
SampleValue
1
2
3
];
""",
    "sheets.yaml": """version: 1
app: starter

dimensions: {}

measures:
  total:
    expression: "Sum(SampleValue)"
    label: "Sample total"
    format: integer
    field_dependencies: [SampleValue]

sheets:
  overview:
    title: "Sample overview"
    grid: [24, 12]
    objects:
      total:
        type: kpi
        title: "Sample total (expected: 6)"
        measure: total
        position: [0, 0, 12, 4]
""",
    "Qlikfile.toml": """version = 1

[targets.sandbox]
# Placeholder only. Live commands require a separately trusted policy.
connection = "configure-me"
script = "load.qvs"
sheets = "sheets.yaml"
""",
}


def init_project(directory: Path) -> dict[str, object]:
    directory.mkdir(parents=True, exist_ok=True)
    for name in _STARTER:
        path = directory / name
        try:
            path.lstat()  # A dangling symlink is also a collision.
        except FileNotFoundError:
            continue
        raise FileExistsError(f"Refusing to overwrite {path}.")

    for name, content in _STARTER.items():
        # Exclusive creation also protects files added after the preflight.
        with (directory / name).open("x", encoding="utf-8", newline="\n") as output:
            output.write(content)

    return {
        "directory": str(directory),
        "created": list(_STARTER),
        "nextStep": "Run `qlix app check` from the project directory (offline).",
    }
