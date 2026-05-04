#!/bin/bash

# Define directories
PROJECT_DIR="/opt/EQLYiJFDeSfojydii36gGcG8mbShz5q0"
LOG_DIR="$PROJECT_DIR/logs"
PYTHON_EXEC="$PROJECT_DIR/venv/bin/python3"

# Ensure log directory exists
mkdir -p "$LOG_DIR"

echo "=================================================="
echo "Restarting Services..."
echo "=================================================="

# Initialize built-in strategies (ensure DB is up to date)
echo "Initializing built-in strategies..."
cd "$PROJECT_DIR"
$PYTHON_EXEC init_builtin_strategy_types.py

# Check if systemd services are installed and active
if systemctl list-units --full -all | grep -q "semail-ai.service"; then
    echo "Detected systemd services. Restarting via systemctl..."
    
    echo "Restarting semail-ai.service..."
    sudo systemctl restart semail-ai.service
    
    echo "Restarting semail-admin.service..."
    sudo systemctl restart semail-admin.service
    
    echo "=================================================="
    echo "Services Restarted Successfully via Systemd!"
    echo "Check status with: sudo systemctl status semail-ai semail-admin"
    echo "=================================================="
else
    echo "Systemd services not found. Falling back to manual restart..."

    # Function to kill process by name
    kill_process() {
        local script_name=$1
        echo "Stopping $script_name..."
        # Use pkill to match full command line (handles absolute paths)
        pkill -f "$script_name"
    }

    # Stop services
    kill_process "app.py"
    kill_process "admin_app.py"
    # Also try to kill gunicorn if running manually without systemd
    kill_process "gunicorn"

    # Wait a moment for ports to clear
    sleep 2

    # Remove lock file to ensure clean start
    rm -f scheduler.lock

    # Start app.py (Trading System & Main UI)
    echo "Starting app.py on port 81..."
    nohup $PYTHON_EXEC app.py --port 81 > "$LOG_DIR/app.log" 2>&1 &
    APP_PID=$!
    echo "app.py started with PID $APP_PID"

    # Start admin_app.py (Admin Dashboard)
    echo "Starting admin_app.py on port 82..."
    nohup $PYTHON_EXEC admin_app.py > "$LOG_DIR/admin_app.log" 2>&1 &
    ADMIN_PID=$!
    echo "admin_app.py started with PID $ADMIN_PID"

    echo "=================================================="
    echo "Services Restarted Successfully (Manual Mode)!"
    echo "Main App PID: $APP_PID"
    echo "Admin App PID: $ADMIN_PID"
    echo "Logs are in $LOG_DIR"
    echo "=================================================="
fi
