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

import asyncio
import datetime
import importlib
import inspect
import json
import logging
import os
import sys
import warnings
from typing import Any

import click
import google.auth
import vertexai
from vertexai._genai import _agent_engines_utils
from vertexai._genai.types import AgentEngine, AgentEngineConfig
from dotenv import load_dotenv

load_dotenv()
# Suppress google-cloud-storage version compatibility warning
warnings.filterwarnings(
    "ignore", category=FutureWarning, module="google.cloud.aiplatform"
)


def generate_class_methods_from_agent(agent_instance: Any) -> list[dict[str, Any]]:
    """Generate method specifications with schemas from agent's register_operations().

    See: https://docs.cloud.google.com/agent-builder/agent-engine/use/custom#supported-operations
    """
    registered_operations = _agent_engines_utils._get_registered_operations(
        agent=agent_instance
    )
    class_methods_spec = _agent_engines_utils._generate_class_methods_spec_or_raise(
        agent=agent_instance,
        operations=registered_operations,
    )
    class_methods_list = [
        _agent_engines_utils._to_dict(method_spec) for method_spec in class_methods_spec
    ]
    return class_methods_list


def parse_key_value_pairs(kv_string: str | None) -> dict[str, str]:
    """Parse key-value pairs from a comma-separated KEY=VALUE string."""
    result = {}
    if kv_string:
        for pair in kv_string.split(","):
            if "=" in pair:
                key, value = pair.split("=", 1)
                result[key.strip()] = value.strip()
            else:
                logging.warning(f"Skipping malformed key-value pair: {pair}")
    return result


def write_deployment_metadata(
    remote_agent: Any,
    metadata_file: str = "deployment_metadata.json",
) -> None:
    """Write deployment metadata to file."""
    metadata = {
        "remote_agent_engine_id": remote_agent.api_resource.name,
        "deployment_target": "agent_engine",
        "is_a2a": False,
        "deployment_timestamp": datetime.datetime.now().isoformat(),
    }

    with open(metadata_file, "w") as f:
        json.dump(metadata, f, indent=2)

    logging.info(f"Agent Engine ID written to {metadata_file}")


def print_deployment_success(
    remote_agent: Any,
    location: str,
    project: str,
) -> None:
    """Print deployment success message with console URL."""
    # Extract agent engine ID and project number for console URL
    resource_name_parts = remote_agent.api_resource.name.split("/")
    agent_engine_id = resource_name_parts[-1]
    project_number = resource_name_parts[1]
    print("\n✅ Deployment successful!")
    service_account = remote_agent.api_resource.spec.service_account
    if service_account:
        print(f"Service Account: {service_account}")
    else:
        default_sa = (
            f"service-{project_number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
        )
        print(f"Service Account: {default_sa}")
    playground_url = f"https://console.cloud.google.com/vertex-ai/agents/locations/{location}/agent-engines/{agent_engine_id}/playground?project={project}"
    print(f"\n📊 Open Console Playground: {playground_url}\n")


@click.command()
@click.option(
    "--project",
    default=None,
    help="GCP project ID (required, can also use PROJECT_ID env var)",
)
@click.option(
    "--location",
    default=None,
    help="GCP region (required, can also use DEPLOYMENT_REGION env var)",
)
@click.option(
    "--display-name",
    default=None,
    help="Display name for the agent engine (required, can also use AGENT_DISPLAY_NAME env var)",
)
@click.option(
    "--description",
    default=None,
    help="Description of the agent (optional, can also use AGENT_DESCRIPTION env var)",
)
@click.option(
    "--source-packages",
    multiple=True,
    default=None,
    help="Source packages to deploy. Can be specified multiple times (e.g., --source-packages=./app --source-packages=./lib)",
)
@click.option(
    "--entrypoint-module",
    default=None,
    help="Python module path for the agent entrypoint (optional, can also use AGENT_ENTRYPOINT_MODULE env var)",
)
@click.option(
    "--entrypoint-object",
    default=None,
    help="Name of the agent instance at module level (optional, can also use AGENT_ENTRYPOINT_OBJECT env var)",
)
@click.option(
    "--requirements-file",
    default=None,
    help="Path to requirements.txt file (optional, can also use AGENT_REQUIREMENTS_FILE env var)",
)
@click.option(
    "--set-env-vars",
    default=None,
    help="Comma-separated list of environment variables in KEY=VALUE format",
)
@click.option(
    "--labels",
    default=None,
    help="Comma-separated list of labels in KEY=VALUE format",
)
@click.option(
    "--service-account",
    default=None,
    help="Service account email to use for the agent engine (optional, can also use SERVICE_ACCOUNT env var)",
)
@click.option(
    "--min-instances",
    type=int,
    default=None,
    help="Minimum number of instances (optional, can also use AGENT_MIN_INSTANCES env var)",
)
@click.option(
    "--max-instances",
    type=int,
    default=None,
    help="Maximum number of instances (optional, can also use AGENT_MAX_INSTANCES env var)",
)
@click.option(
    "--cpu",
    default=None,
    help="CPU limit (optional, can also use AGENT_CPU env var)",
)
@click.option(
    "--memory",
    default=None,
    help="Memory limit (optional, can also use AGENT_MEMORY env var)",
)
@click.option(
    "--container-concurrency",
    type=int,
    default=None,
    help="Container concurrency (optional, can also use AGENT_CONTAINER_CONCURRENCY env var)",
)
@click.option(
    "--num-workers",
    type=int,
    default=None,
    help="Number of worker processes (optional, can also use AGENT_NUM_WORKERS env var)",
)
def deploy_agent_engine_app(
    project: str | None,
    location: str | None,
    display_name: str | None,
    description: str | None,
    source_packages: tuple[str, ...] | None,
    entrypoint_module: str | None,
    entrypoint_object: str | None,
    requirements_file: str | None,
    set_env_vars: str | None,
    labels: str | None,
    service_account: str | None,
    min_instances: int | None,
    max_instances: int | None,
    cpu: str | None,
    memory: str | None,
    container_concurrency: int | None,
    num_workers: int | None,
) -> AgentEngine:
    """Deploy the agent engine app to Vertex AI."""

    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Get configuration from environment variables if not provided as arguments
    # NO DEFAULTS - all values must be provided
    project = project or os.getenv("PROJECT_ID")
    if not project:
        _, project = google.auth.default()
        if not project:
            raise ValueError(
                "Project ID is required. Provide via --project flag or PROJECT_ID environment variable."
            )

    location = location or os.getenv("DEPLOYMENT_REGION")
    if not location:
        raise ValueError(
            "Location is required. Provide via --location flag or DEPLOYMENT_REGION environment variable."
        )
    
    # MODEL_LOCATION is needed for vertexai.init (must be a Vertex AI supported region)
    model_location = os.getenv("MODEL_LOCATION") or location

    display_name = display_name or os.getenv("AGENT_DISPLAY_NAME")
    if not display_name:
        raise ValueError(
            "Display name is required. Provide via --display-name flag or AGENT_DISPLAY_NAME environment variable."
        )

    description = description or os.getenv("AGENT_DESCRIPTION")
    if not description:
        raise ValueError(
            "Description is required. Provide via --description flag or AGENT_DESCRIPTION environment variable."
        )

    if source_packages is None:
        source_packages_env = os.getenv("AGENT_SOURCE_PACKAGES", "./agent")
        source_packages = tuple(source_packages_env.split(","))

    entrypoint_module = entrypoint_module or os.getenv("AGENT_ENTRYPOINT_MODULE", "agent_engine_app")
    entrypoint_object = entrypoint_object or os.getenv("AGENT_ENTRYPOINT_OBJECT", "agent_engine")
    requirements_file = requirements_file or os.getenv("AGENT_REQUIREMENTS_FILE", "agent/app_utils/.requirements.txt")

    service_account = service_account or os.getenv("SERVICE_ACCOUNT")

    # Resource defaults (optional env: AGENT_MIN_INSTANCES, AGENT_MAX_INSTANCES, etc.)
    min_instances = min_instances or (
        int(os.getenv("AGENT_MIN_INSTANCES")) if os.getenv("AGENT_MIN_INSTANCES") else 1
    )
    max_instances = max_instances or (
        int(os.getenv("AGENT_MAX_INSTANCES")) if os.getenv("AGENT_MAX_INSTANCES") else 10
    )
    cpu = cpu or os.getenv("AGENT_CPU") or "4"
    memory = memory or os.getenv("AGENT_MEMORY") or "8Gi"
    container_concurrency = container_concurrency or (
        int(os.getenv("AGENT_CONTAINER_CONCURRENCY"))
        if os.getenv("AGENT_CONTAINER_CONCURRENCY")
        else 9
    )
    num_workers = num_workers or (
        int(os.getenv("AGENT_NUM_WORKERS")) if os.getenv("AGENT_NUM_WORKERS") else 1
    )

    # Parse environment variables and labels if provided
    env_vars = parse_key_value_pairs(set_env_vars)
    labels_dict = parse_key_value_pairs(labels)

    # Set GOOGLE_CLOUD_REGION to match deployment location
    env_vars["GOOGLE_CLOUD_REGION"] = location

    # Add NUM_WORKERS from CLI argument (can be overridden via --set-env-vars)
    if "NUM_WORKERS" not in env_vars:
        env_vars["NUM_WORKERS"] = str(num_workers)

    # Enable telemetry by default for Agent Engine
    if "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY" not in env_vars:
        env_vars["GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY"] = "true"
    if "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT" not in env_vars:
        env_vars["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] = "true"

    print("""
    ╔═══════════════════════════════════════════════════════════╗
    ║                                                           ║
    ║   🤖 DEPLOYING AGENT TO VERTEX AI AGENT ENGINE 🤖         ║
    ║                                                           ║
    ╚═══════════════════════════════════════════════════════════╝
    """)

    # Log deployment parameters
    click.echo("\n📋 Deployment Parameters:")
    click.echo(f"  Project: {project}")
    click.echo(f"  Location: {location}")
    click.echo(f"  Display Name: {display_name}")
    click.echo(f"  Min Instances: {min_instances}")
    click.echo(f"  Max Instances: {max_instances}")
    click.echo(f"  CPU: {cpu}")
    click.echo(f"  Memory: {memory}")
    click.echo(f"  Container Concurrency: {container_concurrency}")
    if service_account:
        click.echo(f"  Service Account: {service_account}")
    if env_vars:
        click.echo("\n🌍 Environment Variables:")
        for key, value in sorted(env_vars.items()):
            click.echo(f"  {key}: {value}")

    source_packages_list = list(source_packages)

    # Initialize vertexai client with deployment location for Agent Engine
    client = vertexai.Client(
        project=project,
        location=location,
    )
    # Initialize vertexai with model location for Vertex AI APIs
    vertexai.init(project=project, location=model_location)
    
    # --- START ADK PATH HARDCODING FIX ---
    
    # 1. Define the SOURCE PACKAGES LIST (Hardcoded for this ADK project structure)
    # This list will be passed to the remote config.
    source_packages_list = ["./agent"]

    # Dynamically import the agent instance to generate class_methods
    # 2. Add source package directories to Python path for local import
    for source_pkg in source_packages_list:
        source_path = os.path.abspath(source_pkg)
        if os.path.isdir(source_path) and source_path not in sys.path:
            sys.path.insert(0, source_path)

    # 3. Import the entrypoint module directly
    # Since ./app is added to sys.path, we can import agent_engine_app directly
    logging.info(f"Importing {entrypoint_module}.{entrypoint_object}")
    module = importlib.import_module(entrypoint_module)
    agent_instance = getattr(module, entrypoint_object)

    # If the agent_instance is a coroutine, await it to get the actual instance
    if inspect.iscoroutine(agent_instance):
        logging.info(f"Detected coroutine, awaiting {entrypoint_object}...")
        agent_instance = asyncio.run(agent_instance)
        pass # placeholder

    # Generate class methods spec from register_operations
    class_methods_list = generate_class_methods_from_agent(agent_instance)

    config = AgentEngineConfig(
        display_name=display_name,
        description=description,
        source_packages=source_packages_list,
        # Send the full module path to remote (e.g., 'app.agent_engine_app')
        # Since source_packages=["./app"], the remote needs the full path
        entrypoint_module=f"agent.{entrypoint_module}",
        entrypoint_object=entrypoint_object,
        class_methods=class_methods_list,
        env_vars=env_vars,
        service_account=service_account,
        requirements_file=requirements_file,
        labels=labels_dict,
        min_instances=min_instances,
        max_instances=max_instances,
        resource_limits={"cpu": cpu, "memory": memory},
        container_concurrency=container_concurrency,
        agent_framework="google-adk",
    )

    # Check if an agent with this name already exists
    existing_agents = list(client.agent_engines.list())
    matching_agents = [
        agent
        for agent in existing_agents
        if agent.api_resource.display_name == display_name
    ]

    # Deploy the agent (create or update)
    if matching_agents:
        click.echo(f"\n📝 Updating existing agent: {display_name}")
    else:
        click.echo(f"\n🚀 Creating new agent: {display_name}")

    click.echo("🚀 Deploying to Vertex AI Agent Engine (this can take 3-5 minutes)...")
    if matching_agents:
        remote_agent = client.agent_engines.update(
            name=matching_agents[0].api_resource.name, config=config
        )
    else:
        remote_agent = client.agent_engines.create(config=config)

    write_deployment_metadata(remote_agent)
    print_deployment_success(remote_agent, location, project)

    return remote_agent


if __name__ == "__main__":
    deploy_agent_engine_app()
