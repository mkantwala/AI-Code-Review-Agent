# PowerShell script to run Makefile targets on Windows
param(
    [Parameter(Mandatory=$true)]
    [string]$Target
)

$ErrorActionPreference = "Stop"

function Run-ValidateEnv {
    Write-Host "Validating environment variables..." -ForegroundColor Cyan
    uv run python validate_env.py
}

function Run-Install {
    Write-Host "Installing dependencies..." -ForegroundColor Cyan
    # Check if uv is installed
    try {
        uv --version | Out-Null
    } catch {
        Write-Host "uv is not installed. Please install it from https://github.com/astral-sh/uv" -ForegroundColor Yellow
        Write-Host "Or run: powershell -c `"irm https://astral.sh/uv/install.ps1 | iex`"" -ForegroundColor Yellow
        exit 1
    }
    uv sync
}

function Run-Playground {
    Run-ValidateEnv
    $message = @"
===============================================================================
| Starting your agent playground...                                        |
|                                                                             |
| Try asking: What is the weather in San Francisco?                         |
|                                                                             |
| IMPORTANT: Select the code-review-agent folder to interact with your agent.          |
===============================================================================
"@
    Write-Host $message -ForegroundColor Green
    uv run adk web . --port 3000 --reload_agents
}

function Run-Test {
    Write-Host "Running tests..." -ForegroundColor Cyan
    uv sync --extra test
    uv run pytest test/ -v
}

function Run-Lint {
    Write-Host "Running code quality checks..." -ForegroundColor Cyan
    uv sync --dev --extra lint
    uv run codespell
    uv run ruff check . --diff
    uv run ruff format . --check --diff
    uv run mypy .
}

# Main execution
switch ($Target.ToLower()) {
    "validate-env" {
        Run-ValidateEnv
    }
    "install" {
        Run-Install
    }
    "playground" {
        Run-Playground
    }
    "test" {
        Run-Test
    }
    "lint" {
        Run-Lint
    }
    default {
        Write-Host "Unknown target: $Target" -ForegroundColor Red
        Write-Host "Available targets: validate-env, install, playground, test, lint" -ForegroundColor Yellow
        exit 1
    }
}
