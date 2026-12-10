"""Frozen OpenFOAM lid-cavity case used by Execution overlay.

H200 copies this tree, then overwrites only the solver's answer files and runs
foamRun. Question text that contradicts this world will fail execution even
when the written files are locally consistent.
"""
from __future__ import annotations

from typing import Any

OPENFOAM_FILES = (
    "0/U",
    "0/p",
    "constant/physicalProperties",
    "constant/momentumTransport",
    "system/blockMeshDict",
    "system/controlDict",
    "system/fvSchemes",
    "system/fvSolution",
)

FIXTURE_CONTRACT: dict[str, Any] = {
    "name": "openfoam-lid-cavity",
    "solver": "incompressibleFluid",
    "patches": ["lid", "stationaryWalls", "frontAndBack"],
    "fields": ["U", "p"],
    "viscosityModel": "constant",
    "nu": "1e-05 [m^2/s]",
    "simulationType": "laminar",
    "mesh": {
        "blocks": [8, 8, 1],
        "cells": 64,
        "scale": 0.1,
        "note": "uniform internalField is size-safe; nonuniform List must have 64 entries unless the answer also writes system/blockMeshDict",
    },
    "time": {"startTime": 0, "endTime": 0.01, "deltaT": 0.005, "writeInterval": 2},
    "fvSolution_required_if_partial": [
        "PIMPLE",
        "pRefCell",
        "pRefValue",
        "pFinal",
        "UFinal",
    ],
    "forbidden_patch_aliases": ["movingWall", "fixedWalls"],
}


def world_owned_by(answer_files: list[str]) -> dict[str, bool]:
    files = set(answer_files)
    return {
        "owns_mesh": "system/blockMeshDict" in files,
        "owns_solver_time": "system/controlDict" in files,
        "owns_velocity_field": "0/U" in files,
        "owns_pressure_field": "0/p" in files,
        "owns_transport": "constant/physicalProperties" in files,
        "owns_schemes": "system/fvSchemes" in files,
        "owns_solution": "system/fvSolution" in files,
    }
