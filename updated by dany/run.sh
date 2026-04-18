#!/bin/bash
export PYTHONPATH="/home/nebula/.local/lib/python3.14/site-packages:$PYTHONPATH"
exec /usr/local/bin/python3 -u zxcv-proxy-server.py
