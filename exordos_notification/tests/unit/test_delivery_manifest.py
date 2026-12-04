# Copyright 2026 Genesis Corporation.
# Licensed under the Apache License, Version 2.0.
import pathlib

import jinja2
import yaml


def test_delivery_exports_independent_unset_variables():
    root = pathlib.Path(__file__).parents[3] / "exordos"
    template = (root / "manifests/notification_delivery.yaml.j2").read_text()
    manifest = yaml.safe_load(jinja2.Template(template).render(version="1.0.0"))

    assert manifest["name"] == "notification_delivery"
    assert set(manifest["requirements"]) == {"core"}
    assert set(manifest["resources"]) == {"$core.vs.variables"}
    variables = manifest["resources"]["$core.vs.variables"]
    assert set(variables) == {
        "notification_delivery_enabled",
        "notification_delivery_endpoint",
    }
    for name, variable in variables.items():
        assert variable["name"] == name
        assert variable["setter"] == {"kind": "selector", "selector_strategy": "latest"}
        assert manifest["exports"][name]["link"] == f"$core.vs.variables.${name}"
    assert set(manifest["exports"]) == set(variables)
    build = yaml.safe_load((root / "exordos.yaml").read_text())
    assert {"manifest": "manifests/notification_delivery.yaml.j2"} in build["build"]["elements"]

    service = yaml.safe_load(
        jinja2.Template((root / "manifests/exordos_notification.yaml.j2").read_text()).render(
            version="1.0.0", images={"exordos_notification": "image"}
        )
    )
    values = service["resources"]["$core.vs.values"]
    for name in variables:
        assert service["imports"][name] == {
            "element": "$notification_delivery",
            "kind": "resource",
            "link": manifest["exports"][name]["link"],
        }
        assert values[name]["variable"] == f"$exordos_notification.imports.${name}:uuid"
    assert values["notification_delivery_enabled"]["value"] is True
    assert values["notification_delivery_endpoint"]["value"] == (
        'f"https://notification.{$exordos_notification.imports.$core_local_domain:name}/api/notification/"'
    )
