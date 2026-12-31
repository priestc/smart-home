#!/bin/bash
# Render sensor_holder.scad to STL.
set -euo pipefail
cd "$(dirname "$0")"
openscad -o sensor_holder.stl sensor_holder.scad
