"""Las variables se reconocen como las escriba la persona (mayúsculas, tildes, espacios, HTML)."""

from __future__ import annotations

import pytest

from orkesta.campaigns.templating import canonical, render, variables

VALUES = {"nombre": "Michelle", "empresa": "Acme Chile", "pais": "Chile"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hola {{Nombre}},", "Hola Michelle,"),
        ("{{ NOMBRE }}, una idea para {{Empresa}}", "Michelle, una idea para Acme Chile"),
        ("{{nombre de la empresa}}", "Acme Chile"),
        ("{{País}}", "Chile"),
        ("{{<span>Nombre</span>}}", "Michelle"),
        ("{{&nbsp;Nombre&nbsp;}}", "Michelle"),
        ("{{first_name}} / {{company}}", "Michelle / Acme Chile"),
        ("{{Cargo|tu equipo}}", "tu equipo"),
        ("{{nombre|}}", "Michelle"),
    ],
)
def test_variables_are_recognized_however_written(text: str, expected: str) -> None:
    assert render(text, VALUES)[0] == expected


def test_html_values_and_fallbacks_are_escaped() -> None:
    assert render("{{cargo|ventas &amp; <b>TI</b>}}", {}, escape=True)[0] == "ventas &amp; TI"


def test_unknown_variables_are_reported() -> None:
    assert canonical("Teléfono") == "telefono"
    assert [v[0] for v in variables("Hola {{Nombre}} {{Teléfono}}")] == ["nombre", "telefono"]
    assert render("{{Cargo}}", VALUES) == ("", ["cargo"])
