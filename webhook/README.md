# Code Review Webhook Listener

Standalone FastAPI app that receives GitHub webhooks and calls your Vertex AI Agent Engine for code review. Deploy to **Google Cloud Run** with Docker.

## Local run

```bash
cd webhook
cp .env.example .env   # edit with your values
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

## Build & run with Docker

```bash
cd webhook
docker build -t code-review-webhook .
docker run -p 8080:8080 --env-file .env code-review-webhook
```

## Deploy to Google Cloud Run

**Note:** Use **Artifact Registry** (not deprecated Container Registry / gcr.io). If you still use gcr.io, migrate with: `gcloud artifacts docker upgrade migrate --projects=YOUR_PROJECT_ID`.

1. **Set env vars** (Cloud Run will inject these, or use Secret Manager):

   - `SECRET_MANAGER_PROJECT_ID` – GCP project ID or number for Secret Manager
   - `SECRET_MANAGER_SECRET_NAME` – Secret containing GitHub App private key (PEM)
   - `APP_ID_GITHUB`, `INSTALLATION_ID_GITHUB`, `MYSELF`
   - `VERTEX_AI_PROJECT_ID`, `VERTEX_AI_LOCATION`, `VERTEX_AI_RESOURCE_ID` – your deployed Agent Engine

2. **Create Artifact Registry repo** (once per project):

   ```bash
   gcloud artifacts repositories create code-review \
     --repository-format=docker \
     --location=REGION \
     --description="Docker repo for code-review-webhook"
   ```

   Use your chosen region (e.g. `us-central1`) for `REGION`.

3. **Build and push** (replace `YOUR_PROJECT_ID` and `REGION` with your GCP project ID and region, e.g. `us-central1`):

   ```bash
   cd webhook
   gcloud builds submit --tag REGION-docker.pkg.dev/YOUR_PROJECT_ID/code-review/code-review-webhook
   ```

   Example (do not use literally; substitute your project and region):

   ```bash
   gcloud builds submit --tag us-central1-docker.pkg.dev/your-gcp-project-id/code-review/code-review-webhook
   ```

4. **Deploy to Cloud Run** (use the **Artifact Registry** image URL; replace placeholders with your values):

   ```bash
   gcloud run deploy code-review-webhook \
     --image REGION-docker.pkg.dev/YOUR_PROJECT_ID/code-review/code-review-webhook:latest \
     --platform managed \
     --region REGION \
     --allow-unauthenticated \
     --set-env-vars "SECRET_MANAGER_PROJECT_ID=YOUR_PROJECT_ID,SECRET_MANAGER_SECRET_NAME=your-github-app-private-key,APP_ID_GITHUB=your-app-id,INSTALLATION_ID_GITHUB=your-installation-id,MYSELF=your-github-username,VERTEX_AI_PROJECT_ID=YOUR_PROJECT_ID,VERTEX_AI_LOCATION=REGION,VERTEX_AI_RESOURCE_ID=your-agent-engine-resource-id"
   ```

   For sensitive values you can use **Secret Manager** instead: `--set-secrets=SECRET_MANAGER_SECRET_NAME=your-secret:latest`. See [Cloud Run secrets](https://cloud.google.com/run/docs/configuring/services/secrets).

5. **Webhook URL**: After deploy, set your GitHub App’s **Webhook URL** to `https://<service-url>/webhook`. See [Create a GitHub App and add webhook](#create-a-github-app-and-add-webhook) below.

## Create a GitHub App and add webhook

To receive pull request events and post review comments:

1. **Create a GitHub App** (GitHub → **Settings** → **Developer settings** → **GitHub Apps** → **New GitHub App**).
2. Set **Webhook URL** to your Cloud Run URL: `https://<your-cloud-run-service-url>/webhook`.
3. Under **Subscribe to events**, enable **Pull requests**. Set **Repository permissions** (e.g. Pull requests: Read and write, Contents: Read-only).
4. **Generate a private key** and store the PEM in Secret Manager; set `SECRET_MANAGER_SECRET_NAME` to that secret’s name.
5. **Install the App** on your org/repos and set `INSTALLATION_ID_GITHUB` (from the installation URL). Set `APP_ID_GITHUB` from the App’s **General** page.

Full step-by-step is in the [main README](../README.md#-create-a-github-app-and-add-webhook).

## Health check

- `GET /health` – returns `{"status": "healthy", "service": "code-review-webhook-listener"}`
