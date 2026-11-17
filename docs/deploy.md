# Deploying to EC2 (behind CloudFront)

Every push to `main` is tested, built into two Docker images and deployed to one EC2 instance, with no manual steps. Visitors use CloudFront's address (`https://dxxxx.cloudfront.net`). It has a trusted certificate, so there is no browser warning, and the microphone (which browsers only allow on HTTPS) works on any computer or phone you share the link with. No domain is needed.

```mermaid
flowchart LR
  Dev[git push main] --> GH[GitHub Actions]
  GH -->|1. pytest + npm test| B[2. build images]
  B -->|push :sha and :latest| R[(ghcr.io)]
  B --> D[3. deploy over SSH]
  D -->|copy compose file, pull, up -d, health check| EC2
  User[Browser] -->|HTTPS| CF[CloudFront dxxxx.cloudfront.net]
  CF -->|HTTP :8000 + X-Origin-Verify| N
  subgraph EC2[EC2 instance, Elastic IP]
    N[web: nginx :8000<br/>React app] -->|/api, /health| BE[backend: uvicorn]
    BE --- V[(volume genie-data)]
  end
  BE -->|instance role| AWS[Bedrock, DynamoDB]
  EC2 -.->|each deploy writes backend.env, instance role| SM[(Secrets Manager genie/backend)]
  BE --> EL[ElevenLabs]
  User -.->|live speech, WebSocket| EL
```

- **web** (`frontend/Dockerfile`): nginx serves the built React app and proxies `/api` and `/health` to the backend, on port 8000. It refuses any request that lacks CloudFront's secret header (and refuses to start while `ORIGIN_VERIFY_SECRET` is empty), takes the visitor's IP from `CloudFront-Viewer-Address` (so the per-IP rate limits see each visitor) but only on a request that carried the secret, and streams `/api` responses without buffering them. Config: `deploy/nginx/default.conf.template`.
- **backend** (`backend/Dockerfile`): the FastAPI app. It has no published port, so only nginx reaches it, and it believes `X-Forwarded-For` only from the `proxy` network it shares with nginx (`FORWARDED_ALLOW_IPS`, subnet `GENIE_SUBNET`, default `172.30.250.0/24`). Accounts and the session secret live in the `genie-data` volume, which deploys never touch.
- **Settings and API keys** (what `backend/.env` holds locally) are stored in **AWS Secrets Manager**, never in git or in the images. Before each restart, the deploy reads the secret through the instance's IAM role and writes it to `/opt/genie/backend.env` (`deploy/fetch-backend-env.sh`), which Compose passes to the backend as environment variables. GitHub never sees the values and holds no AWS credentials.
- **The workflow** (`.github/workflows/deploy.yml`): `test` runs on every push and pull request: both test suites, and `nginx -t` on the nginx config filled in with a 64-character secret, as on EC2. `build` and `deploy` run only on `main` and only after the tests pass. The images are tagged with the commit SHA, which makes rollback a matter of deploying an older SHA. Runs on `main` (pushes and rollbacks) go one at a time, in the order they started, so an older commit can never build or deploy after a newer one. If several pushes land while a run is going, only the newest one waits; GitHub cancels the ones in between.

Traffic is HTTPS from the browser to CloudFront, and plain HTTP from CloudFront to the instance. Only CloudFront can reach port 8000 (security group), and nginx also checks the `X-Origin-Verify` secret. The login cookie is marked `Secure` (`SESSION_COOKIE_SECURE=true`), and browsers only see HTTPS. Even so, requests between CloudFront and EC2 are not encrypted.

## What lives where on the server
Everything is in `/opt/genie`:

| File | What it is | Written by |
|---|---|---|
| `docker-compose.yml` | Copy of `deploy/docker-compose.yml` from the commit whose images are running (for a rollback, the older commit's) | Every deploy (copied to `incoming/` first, and put back if the deploy fails) |
| `fetch-backend-env.sh` | Copy of `deploy/fetch-backend-env.sh`: writes `backend.env` from Secrets Manager | Every deploy (via `incoming/`) |
| `.env` | `TAG` (the last version that passed the health check), `ORIGIN_VERIFY_SECRET`, `BACKEND_SECRET_ID` (the secret's name, `genie/backend`) and `BACKEND_SECRET_REGION` (empty = the instance's region) | `ec2-setup.sh` once; deploys update `TAG` only, and only once the new version is healthy |
| `backend.env` | The backend settings and API keys, copied from the secret (mode 600) | Every deploy, from Secrets Manager. Don't edit it: the next deploy overwrites it |

If the secret can't be read, the deploy stops before it touches the running containers, and the previous `backend.env` is kept.

To manage the file by hand instead, set `BACKEND_SECRET_ID=` (empty) in `/opt/genie/.env` and write `backend.env` yourself. Deploys then leave it alone.

Accounts are in the Docker volume `genie_genie-data`, not in a file you edit.

## One-time setup
These steps are done by hand once, in the AWS console and on the instance. Use the AWS region of your Knowledge Base where it matters (the instance can be anywhere).

### 1. Launch the instance
1. EC2 → **Launch instance**: **Ubuntu Server 24.04 LTS** (64-bit x86), **t3.small** (2 GB RAM; a t3.micro is tight), 20 GB **gp3** storage. Create or pick a key pair for your own SSH access.
2. **Elastic IP**: EC2 → Elastic IPs → **Allocate**, then **Associate** it with the instance. The address then survives stops and starts. Note its **public IPv4 DNS** name, which looks like `ec2-3-110-42-7.ap-south-1.compute.amazonaws.com` (instance → Networking tab). CloudFront needs a name, not an IP.

### 2. Give it AWS access (IAM role)
IAM → Roles → **Create role** → trusted entity **AWS service, EC2**. Add an inline policy like this one, with your account id and region filled in:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "Bedrock",
      "Effect": "Allow",
      "Action": ["bedrock:Retrieve", "bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      "Resource": "*"
    },
    {
      "Sid": "IncidentsRead",
      "Effect": "Allow",
      "Action": ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
      "Resource": [
        "arn:aws:dynamodb:<region>:<account-id>:table/genie_snow_incident",
        "arn:aws:dynamodb:<region>:<account-id>:table/genie_snow_journal"
      ]
    },
    {
      "Sid": "BackendSettings",
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:<region>:<account-id>:secret:genie/backend-??????"
    }
  ]
}
```

- `-??????` is there because Secrets Manager adds six random characters to every secret's ARN. The policy lets the role read only this one secret.
- The secret uses the default `aws/secretsmanager` key, so the role needs no KMS permission. If you pick your own KMS key, also allow `kms:Decrypt` on it.

- `"Resource": "*"` on Bedrock is the simple choice. To narrow it, list the Knowledge Base ARN, the inference profiles (`BEDROCK_MODEL_ID`, `AGENT_MODEL_ID`, `TALKER_MODEL_ID`) and the foundation models behind them. A `us.` cross-region profile routes to several regions, so its foundation-model ARNs must allow all of them. `INTENT_MODEL_ID` is no longer read; the agent replaced it, so remove it from the `genie/backend` secret and set `AGENT_MODEL_ID` if you used a model other than the default Haiku.
- To load the sample incidents from the instance (step 8), also allow `dynamodb:CreateTable`, `DescribeTable`, `DescribeTimeToLive`, `UpdateTimeToLive`, `PutItem`, `BatchWriteItem` and `DeleteItem` on the four tables it creates (the two incident tables, `genie_agent_actions` and `genie_answer_memory`). They can be removed afterwards.
- `INCIDENT_ADMIN_ENABLED` must stay `false` here (see the README), so the role needs no `UpdateItem`.
- `AGENT_ACTIONS_ENABLED` (default `false`) lets the agent change incidents for the owner after they confirm, and does work here. Turn it on only if the owner account is safe on this site. It then needs one more statement:

  ```json
  {
    "Sid": "AgentActions",
    "Effect": "Allow",
    "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:DeleteItem"],
    "Resource": [
      "arn:aws:dynamodb:<region>:<account-id>:table/genie_snow_incident",
      "arn:aws:dynamodb:<region>:<account-id>:table/genie_snow_journal",
      "arn:aws:dynamodb:<region>:<account-id>:table/genie_agent_actions"
    ]
  }
  ```

  Create the `genie_agent_actions` table first (step 8's seed script does it, or by hand: partition key `user_id` String, with TTL on `expires_at`).
- `CONTINUE_ANSWER_ENABLED` (default `true`) remembers each account's last grounded answer so "tell me more" can go on with it. It needs the `genie_answer_memory` table (step 8's seed script creates it, or by hand: partition key `user_id` String, with TTL on `expires_at`) and one more statement. Without it, answers still work: each one logs "Could not remember the answer" and "tell me more" searches again instead.

  ```json
  {
    "Sid": "GenieAnswerMemory",
    "Effect": "Allow",
    "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
    "Resource": "arn:aws:dynamodb:<region>:<account-id>:table/genie_answer_memory"
  }
  ```
- `TOPIC_CATALOG_ENABLED` (default `false`) offers verified topics when something is not found (see the README). Turn it on in the `genie/backend` secret only once the catalog exists and the role has the statement below. Build the catalog from a machine with your own credentials: `python -m scripts.build_topic_catalog` creates the `genie_topic_catalog` table (on demand; partition key `version` String, sort key `topic_id` String) and fills it. The role then needs to read the table, and to call the embedding model (`TOPIC_EMBEDDING_MODEL_ID`, Titan Text Embeddings V2), which the `Bedrock` statement above already allows when its resource is `*`; a narrowed one must list `arn:aws:bedrock:<region>::foundation-model/amazon.titan-embed-text-v2:0`. `bedrock:ListIngestionJobs` is optional: with it, the backend warns at startup when the knowledge base was synced after the catalog was built. If the table or a permission is missing, answers still work, without suggestions, and the backend logs one warning saying what is missing.

  ```json
  {
    "Sid": "GenieTopicCatalog",
    "Effect": "Allow",
    "Action": ["dynamodb:GetItem", "dynamodb:Query"],
    "Resource": "arn:aws:dynamodb:<region>:<account-id>:table/genie_topic_catalog"
  },
  {
    "Sid": "GenieTopicCatalogFreshness",
    "Effect": "Allow",
    "Action": "bedrock:ListIngestionJobs",
    "Resource": "arn:aws:bedrock:<region>:<account-id>:knowledge-base/<kb-id>"
  }
  ```

Attach the role: instance → Actions → Security → **Modify IAM role**.

The containers read the role through the instance metadata service. Docker adds one network hop, so raise the hop limit to 2 (AWS CLI, or instance → Actions → Instance settings → **Modify instance metadata options**):

```
aws ec2 modify-instance-metadata-options --instance-id <instance-id> --http-tokens required --http-put-response-hop-limit 2
```

Without this, boto3 inside the container finds no credentials and every question fails with "Knowledge base or incident data request failed".

### 3. Security group
Edit the instance's security group so its inbound rules are exactly:

| Type | Port | Source |
|---|---|---|
| Custom TCP | 8000 | Prefix list `com.amazonaws.global.cloudfront.origin-facing` |
| SSH | 22 | See below |

- The CloudFront prefix list only lets CloudFront reach port 8000, so nobody can bypass it by using the IP directly. It counts as about 55 rules toward the security group's limit of 60, so keep it in a group of its own with only the SSH rule.
- **SSH**: GitHub's hosted runners connect from a wide, changing set of Azure addresses, so the deploy needs port 22 open to `0.0.0.0/0`. Ubuntu on EC2 already only allows key login (no passwords), and the deploy key is used for nothing else. If that is not acceptable, a self-hosted runner or AWS SSM can replace SSH later.

### 4. Prepare the instance
From your computer, in the repository folder:

```
scp -i <your-key.pem> deploy/ec2-setup.sh ubuntu@<elastic-ip>:~
ssh -i <your-key.pem> ubuntu@<elastic-ip> "sudo bash ec2-setup.sh"
```

No SSH client handy? Use instance → **Connect** → **EC2 Instance Connect**, which opens a terminal in the browser. Then fetch the script (`curl -fsSL https://raw.githubusercontent.com/shivam-avahi/genie-voice-assistant/main/deploy/ec2-setup.sh -o ec2-setup.sh` if the repository is public, or paste it into `nano ec2-setup.sh`) and run `sudo bash ec2-setup.sh`.

It does the following:
- installs Docker, the Compose plugin and the AWS CLI
- creates `/opt/genie` and `/opt/genie/.env`, with `BACKEND_SECRET_ID=genie/backend`
- prints a random **ORIGIN_VERIFY_SECRET**. Keep it for step 6.

Running it again is safe and keeps the existing values.

### 5. Store the backend settings in Secrets Manager
Secrets Manager (in the same region as the instance) → **Store a new secret** → **Other type of secret**. Give it the backend settings in one of two ways:

- **Key/value** tab: one row per setting, e.g. key `ELEVENLABS_API_KEY`, value your key. This is easy to edit later, one value at a time. A value cannot contain a single quote (`'`).
- **Plaintext** tab: paste your whole local `backend/.env`, after changing the production values below. This is quicker the first time. Edit it the same way later.

Use the settings from `backend/.env.example` and your local `backend/.env`. These values differ in production:

```
ELEVENLABS_API_KEY=<your key>
AWS_REGION=<region of the Knowledge Base>
KB_ID=<knowledge base id>
BEDROCK_MODEL_ID=<model or inference profile>
FRONTEND_ORIGIN=https://<dxxxx>.cloudfront.net   # fill in after step 6
SESSION_COOKIE_SECURE=true
INCIDENT_ADMIN_ENABLED=false
OWNER_USERNAME=<your username>                   # the only two accounts that can sign in
OWNER_PASSWORD=<8-128 characters>
OWNER_NAME=<what Genie calls you>
TESTER_USERNAME=<the tester's username>
TESTER_PASSWORD=<8-128 characters>
TESTER_NAME=<what Genie calls the tester>
TESTER_QUESTIONS_PER_HOUR=30
```

- **Encryption key:** leave it as `aws/secretsmanager`.
- **Next** → **Secret name:** `genie/backend` (what `BACKEND_SECRET_ID` says) → keep **rotation off** → **Store**.
- **No AWS keys:** do not put `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` or `AWS_SESSION_TOKEN` in it. The instance role provides credentials.
- **Another region:** if the secret is in a different region from the instance, set `BACKEND_SECRET_REGION=<region>` in `/opt/genie/.env`, and use that region in the policy's ARN in step 2.
- **Accounts:** add the `OWNER_*` and `TESTER_*` settings before the first deploy that has them, or nobody can sign in. The backend creates both accounts when it starts, and a bad value (a password under 8 characters, a username with spaces, the same username twice) stops it, with the setting named in `docker compose logs backend`. To change a password, edit the secret and redeploy (or restart the backend after the deploy job rewrites `backend.env`); that account is signed out everywhere.
- **Costs:** every question costs Bedrock and ElevenLabs credits. Only the two accounts can use the app: the tester is held to `TESTER_QUESTIONS_PER_HOUR` questions an hour (the count resets when the backend restarts) and the per-IP rate limits; the owner has no limits.

The deploy job's log shows `Wrote backend.env from secret 'genie/backend' (<region>)` when the instance could read it. It never prints the values.

### 6. Create the CloudFront distribution
CloudFront → **Create distribution**. If the console asks for a pricing plan, pay-as-you-go is what this guide assumes. Its free tier covers 1 TB and 10 million requests a month.

**Origin**
- Origin domain: the instance's **public IPv4 DNS** name from step 1 (type it in; it is not in the list).
- Protocol: **HTTP only**, HTTP port **8000**.
- **Add custom header**: name `X-Origin-Verify`, value = the secret from step 4.
- Additional settings: **Response timeout 60** seconds, **Keep-alive timeout 60** seconds.

**Default cache behavior** (the page, `/vad/*` and every `/api` call)
- Viewer protocol policy: **Redirect HTTP to HTTPS**.
- Allowed HTTP methods: **GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE**.
- Cache policy: **CachingDisabled**.
- Origin request policy: **AllViewerAndCloudFrontHeaders-2022-06**. It forwards the login cookie, query strings and `CloudFront-Viewer-Address` (the visitor's IP).
- Response headers policy: none.
- No WAF needed. Leave *Compress objects automatically* as it is (CachingDisabled never compresses, which keeps streamed answers flowing).

Create the distribution, then add one more behavior under **Behaviors → Create behavior**:
- Path pattern **`/assets/*`**, the same origin, **Redirect HTTP to HTTPS**, methods **GET, HEAD**, cache policy **CachingOptimized**, origin request policy none.

Vite puts a hash in every file name under `/assets/`, so caching them is safe, and a deploy never needs a CloudFront invalidation. That is why GitHub needs no AWS credentials.

When the distribution is **Enabled** (a few minutes), copy its domain name (`dxxxx.cloudfront.net`) into `FRONTEND_ORIGIN` in the `genie/backend` secret, as `https://dxxxx.cloudfront.net` (Secrets Manager → the secret → **Retrieve secret value** → **Edit**).

### 7. GitHub secrets and the deploy key
Create a key used only for deploying, on your computer:

```
ssh-keygen -t ed25519 -f genie_deploy -N "" -C "github-deploy"
ssh -i <your-key.pem> ubuntu@<elastic-ip> "cat >> ~/.ssh/authorized_keys" < genie_deploy.pub
ssh-keyscan -H <elastic-ip>
```

In GitHub: repository → Settings → Secrets and variables → **Actions** → New repository secret:

| Secret | Value |
|---|---|
| `EC2_HOST` | The Elastic IP |
| `EC2_USER` | `ubuntu` |
| `EC2_SSH_KEY` | The whole content of the private key file `genie_deploy` |
| `EC2_KNOWN_HOSTS` | Optional, recommended: the output of `ssh-keyscan -H <elastic-ip>`. It pins the server's key; without it the workflow trusts whatever key answers at that address |

Delete the local `genie_deploy` files once the secret is saved, or keep them somewhere safe.

Optional repository **variables** (same page, Variables tab) `VITE_VOICE_BARGE_IN` and `VITE_VOICE_INTERRUPT` set the two frontend voice switches (see `frontend/.env.example`). They are built into the page, so they take effect on the next deploy. `frontend/.env` is not used by the image.

### 8. First deploy
Push to `main` (or Actions → **Test, build and deploy** → Run workflow). The deploy job copies the compose file and `fetch-backend-env.sh`, writes `backend.env` from the secret, pulls the images and starts them. It fails if the secret can't be read or the app is not healthy within 60 s. In the second case it first puts the previous compose file and version back and starts them again (the job log says whether that worked). On the very first deploy there is no previous version, so the failed one is left as it is.

Then check it:

```
ssh ubuntu@<elastic-ip>
cd /opt/genie
docker compose ps                       # backend and web: healthy
docker compose exec backend python -c "import boto3; print(boto3.client('sts').get_caller_identity()['Arn'])"
                                        # shows the instance role (assumed-role/...)
```

Open `https://dxxxx.cloudfront.net` on a laptop and a phone. There should be no warning, a typed question should stream its answer, and voice mode should hear you. `http://<elastic-ip>:8000` from outside should time out, which is the security group at work.

To load the sample incidents (needs the extra DynamoDB permissions in step 2):

```
docker compose exec backend python -m scripts.seed_incidents
```

## Everyday use
- **Deploy**: push to `main`. The new version is live a few minutes later; watch it under the repository's **Actions** tab.
- **Roll back**: a deploy that fails its health check rolls itself back to the version in `TAG` in `/opt/genie/.env`. To go back to an older version by choice: Actions → **Test, build and deploy** → **Run workflow** on `main`, with `tag` set to the full 40-character SHA of the commit to go back to (any commit that was deployed before; its images are on ghcr.io). That skips test and build. The old images run with that commit's `docker-compose.yml`; the deploy scripts (`remote-deploy.sh`, `fetch-backend-env.sh`) are always main's.
- **Disk**: after each healthy deploy, the instance deletes the images of every other version and keeps only the one running. Older versions are pulled again from ghcr.io when you roll back to them.
- **Logs**: `cd /opt/genie && docker compose logs -f backend` (or `web` for nginx). Logs are capped at 5 × 10 MB per container.
- **Change a setting**: edit the `genie/backend` secret in Secrets Manager (**Retrieve secret value** → **Edit** → **Save**). Then either re-run the workflow (Actions → **Run workflow**, with `tag` set to the SHA that is running, so nothing is rebuilt) or run this on the instance:
  ```
  cd /opt/genie && bash fetch-backend-env.sh && docker compose up -d
  ```
  Compose recreates the backend only when a value really changed. Secrets Manager keeps the previous version of the secret, so a bad edit can be undone in the console.
- **Restart / reboot**: the containers restart on their own after a reboot, on the same version.
- **Back up accounts**:
  ```
  docker run --rm -v genie_genie-data:/data -v "$PWD":/backup alpine tar czf /backup/genie-data.tgz -C /data .
  ```
  Restore by extracting into the same volume while the backend is stopped.
- **Rotate the origin secret**: set a new value (`openssl rand -hex 32`) in both the CloudFront origin's `X-Origin-Verify` header and `/opt/genie/.env`, then `docker compose up -d`. Requests fail with 403 in between, so do both within a minute.
- **The images** are private packages under your GitHub account (Packages tab). The deploy job logs the server in with its own short-lived token and logs out afterwards, so no GitHub token is stored on the server. To pull by hand, use `docker login ghcr.io` with a personal access token that has `read:packages`, and log out after.

## Run the containers locally
The same images run on your computer, for example to try a change to the Dockerfiles:

```
copy backend\.env deploy\backend.env
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.build.yml up --build
```

Open http://localhost:8000. It is the same port as `uvicorn --port 8000`, so stop that first. `docker-compose.build.yml` publishes it on 127.0.0.1 only (this needs Docker Compose 2.24.4 or later), so other machines on your network cannot reach it. If Docker says the `proxy` network's subnet overlaps another one, set a free `GENIE_SUBNET` in `deploy/.env`. `docker-compose.build.yml` also sets `ALLOW_NO_ORIGIN_SECRET=1`, so nginx starts without `ORIGIN_VERIFY_SECRET` and does not check `X-Origin-Verify`; never set it on EC2. `localhost` counts as secure, so voice works. The container has no AWS credentials of its own: add `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` (and `AWS_SESSION_TOKEN`) to `deploy/backend.env` for a local try. `deploy/backend.env` is git-ignored. The incident editor does not work through nginx, since requests no longer come from the backend's own machine.

## Costs (roughly)
- **t3.small**: about $15 a month on demand (less with a savings plan).
- **Elastic IP**: AWS charges for every public IPv4 address, about $3.60 a month.
- **20 GB gp3**: about $1.60 a month.
- **CloudFront**: free tier, then per GB.
- **ghcr.io**: free for this use.
- **Secrets Manager**: $0.40 a month for the secret, plus $0.05 per 10,000 reads (one read per deploy).
- **Bedrock and ElevenLabs**: per question, as when running locally.

## When something goes wrong
| Symptom | Likely cause |
|---|---|
| CloudFront shows **502** or **504** | The origin is wrong (must be the public DNS name, HTTP only, port 8000), the security group lacks the CloudFront prefix list, or the containers are down (`docker compose ps`) |
| The web container keeps restarting; `docker compose logs web` says `ORIGIN_VERIFY_SECRET is empty` | `ORIGIN_VERIFY_SECRET` in `/opt/genie/.env` is empty. Set it to the `X-Origin-Verify` value on the CloudFront origin, then run `docker compose up -d`. Deploys stop with the same message before changing anything |
| **403** on every page | `X-Origin-Verify` in CloudFront does not match `ORIGIN_VERIFY_SECRET` in `/opt/genie/.env` (after changing `.env`, run `docker compose up -d`) |
| Questions fail with "Knowledge base or incident data request failed" | No AWS credentials in the container (metadata hop limit not 2, or no role attached), a missing permission, or the wrong `AWS_REGION`/`KB_ID`. `docker compose logs backend` shows the AWS error |
| Signing in does not stick | `FRONTEND_ORIGIN` or `SESSION_COOKIE_SECURE` is wrong, or the default behavior's origin request policy is not AllViewerAndCloudFrontHeaders (cookies not forwarded) |
| The answer appears all at once instead of streaming | The default behavior uses a caching policy instead of CachingDisabled |
| Deploy job: `Permission denied (publickey)` | `EC2_SSH_KEY` is not the private key whose `.pub` is in `~/.ssh/authorized_keys`, or `EC2_USER` is wrong |
| Deploy job: `Host key verification failed` | The instance was replaced; update `EC2_KNOWN_HOSTS` |
| Deploy job: `AccessDeniedException` reading the secret | The role's policy lacks the `BackendSettings` statement, or its ARN has the wrong region, account or name. The ARN must end in `genie/backend-??????` |
| Deploy job: `ResourceNotFoundException` | No secret named `BACKEND_SECRET_ID` in that region. Check the name, or set `BACKEND_SECRET_REGION` in `/opt/genie/.env` |
| Deploy job: `Unable to locate credentials` | No IAM role attached to the instance |
| Deploy job: `a value cannot contain a single quote` | A key/value entry contains `'`. Change the value, or store the settings as plaintext `.env` instead |
| Deploy job: `aws is not installed` | Run `sudo bash ec2-setup.sh` again; it installs the AWS CLI |
| Deploy job: `did not become healthy`, then `Rolled back` | The new version is broken; the previous one is running again. The log above the rollback shows `docker compose ps` and the last 100 log lines of the failed version |
| Deploy job: `The rollback ... did not become healthy either` | Both versions fail. Run `docker compose ps` and `docker compose logs` on the instance. A common cause is the previous images no longer being on the instance (`docker image ls`), for example after a manual `docker image rm` |
| Deploy job: `tag must be a full 40-character commit SHA` | The `tag` input of a manual run is a short SHA or a name. Copy the full SHA from the commit page |
| Deploy job: `denied` when pulling | The workflow needs `packages: read` (it has it). Check the packages' **Manage Actions access** includes this repository |
