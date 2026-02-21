# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Agent Engine deployment entrypoint.
Follows Google Cloud ADK pattern: https://docs.cloud.google.com/agent-builder/agent-engine/quickstart-adk

This module simply exports the AdkApp for deployment.
All initialization (telemetry, logging, etc.) is handled by ADK at runtime.
"""

# Import the AdkApp instance from agent.py
# Support both package-style and direct imports
try:
    # Try package-style import (for remote deployment with app. prefix)
    from agent.agent import app
except ImportError:
    # Fallback to direct import (for local testing when app is in sys.path)
    from agent import app

# Export the app as the main entrypoint for Agent Engine deployment
# ADK handles all initialization automatically at runtime
agent_engine = app
