"""Check that scanner-only grouping stays aligned with service build configs."""

import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_shared_services_remain_compatible():
    paths = next(line.split("=", 1)[1].split(",") for line in
                 (ROOT / "sonar-project.properties").read_text().splitlines()
                 if line.startswith("sonar.typescript.tsconfigPaths="))
    assert "bin/ci/tsconfig.sonar-extra.json" in paths
    shared = "bin/ci/tsconfig.sonar-services.json"
    assert shared in paths
    path = ROOT / shared
    group = json.loads(path.read_text())
    assert group["include"]
    for pattern in group["include"]:
        assert pattern.endswith("/src/**/*")
        service = (path.parent / pattern.removesuffix("/src/**/*")).resolve()
        config = service / "tsconfig.json"
        assert str(config.relative_to(ROOT)) not in paths
        build = json.loads(config.read_text())
        assert build["include"] == ["src/**/*"] and build["exclude"] == ["node_modules", "dist"]
        assert set(build) == {"compilerOptions", "include", "exclude"}
        options = build["compilerOptions"]
        for key in ("outDir", "rootDir", "declaration", "declarationMap", "sourceMap"):
            options.pop(key, None)
        assert dict(options, noEmit=True) == group["compilerOptions"], config
