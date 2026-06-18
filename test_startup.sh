#!/bin/bash
cd /mnt/c/Users/LAP14372/Desktop/AI/fnb-vietnam-chatbot
venv/bin/python main.py > /tmp/agent_startup.log 2>&1 &
AGENT_PID=$!
sleep 8
if kill -0 $AGENT_PID 2>/dev/null; then
    echo "RUNNING pid=$AGENT_PID"
    kill $AGENT_PID
else
    echo "CRASHED"
    cat /tmp/agent_startup.log
fi
