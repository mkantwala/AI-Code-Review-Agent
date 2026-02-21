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
Environment configuration utilities.

This module provides utilities for loading and validating environment variables.
All configuration must be provided via environment variables. No default values are provided.
"""

import os
import sys
from typing import Optional


class EnvironmentVariableError(Exception):
    """Raised when a required environment variable is missing."""
    pass


def get_required_env(var_name: str, description: Optional[str] = None) -> str:
    """
    Get a required environment variable.
    
    Args:
        var_name: Name of the environment variable
        description: Optional description of what the variable is used for
        
    Returns:
        The value of the environment variable
        
    Raises:
        EnvironmentVariableError: If the environment variable is not set
    """
    value = os.getenv(var_name)
    if value is None or value.strip() == "":
        error_msg = f"Required environment variable '{var_name}' is not set."
        if description:
            error_msg += f" {description}"
        error_msg += "\nPlease set this variable in your environment or .env file."
        raise EnvironmentVariableError(error_msg)
    return value


def get_optional_env(var_name: str, allow_empty: bool = False) -> Optional[str]:
    """
    Get an optional environment variable.
    
    Args:
        var_name: Name of the environment variable
        allow_empty: If False, treats empty strings as None
        
    Returns:
        The value of the environment variable or None if not set
    """
    value = os.getenv(var_name)
    if value is not None and not allow_empty and value.strip() == "":
        return None
    return value


def validate_required_env_vars(required_vars: dict[str, str]) -> None:
    """
    Validate that all required environment variables are set.
    
    Args:
        required_vars: Dictionary mapping variable names to their descriptions
        
    Raises:
        EnvironmentVariableError: If any required variables are missing
    """
    missing_vars = []
    
    for var_name, description in required_vars.items():
        value = os.getenv(var_name)
        if value is None or value.strip() == "":
            missing_vars.append(f"  - {var_name}: {description}")
    
    if missing_vars:
        error_msg = (
            "ERROR: Required environment variables are missing:\n\n"
            + "\n".join(missing_vars)
            + "\n\nPlease set these variables in your environment or .env file.\n"
            + "See env.example for reference.\n"
        )
        print(error_msg, file=sys.stderr)
        raise EnvironmentVariableError("Missing required environment variables")


def load_env_file(env_file: str = ".env") -> None:
    """
    Load environment variables from a .env file if it exists.
    
    Args:
        env_file: Path to the .env file
    """
    if not os.path.exists(env_file):
        return
    
    with open(env_file, 'r') as f:
        for line in f:
            line = line.strip()
            # Skip comments and empty lines
            if not line or line.startswith('#'):
                continue
            # Parse KEY=VALUE format
            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip()
                # Remove quotes if present
                if value.startswith('"') and value.endswith('"'):
                    value = value[1:-1]
                elif value.startswith("'") and value.endswith("'"):
                    value = value[1:-1]
                # Only set if not already in environment
                if key not in os.environ:
                    os.environ[key] = value

