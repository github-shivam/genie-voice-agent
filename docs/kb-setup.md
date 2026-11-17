# Creating the Bedrock Knowledge Base

1. **Model access.** In the AWS console, open Amazon Bedrock in your chosen region and request access to:
   - a Claude model for answering (you will use its model ID or inference-profile ID as `BEDROCK_MODEL_ID`),
   - Titan Text Embeddings V2 for embeddings.
2. **Documents.** Create an S3 bucket and upload your source files (PDF, DOCX, TXT, MD, HTML).
3. **Knowledge base.** Bedrock → Knowledge bases → Create knowledge base with vector store.
   - Data source: the S3 bucket from step 2.
   - Embeddings model: Titan Text Embeddings V2.
   - Vector store: quick create. OpenSearch Serverless has a minimum running cost; S3 Vectors is cheaper for development if your region supports it.
4. **Sync.** Open the data source and click **Sync**. Re-sync whenever documents change, and rebuild the topic catalog after every sync (step 8).
5. **Copy the Knowledge Base ID** into `KB_ID` in `backend/.env`.
6. **IAM permissions** for the credentials the backend uses:
   - `bedrock:Retrieve` on the knowledge base ARN,
   - `bedrock:InvokeModel` (used by Converse) on the model, or on the inference profile and the foundation models behind it.
7. **Tune retrieval.** If good questions come back as "not found", lower `MIN_RELEVANCE_SCORE`. If unrelated questions get answers, raise it. Test with a few questions from your documents and a few unrelated ones.
8. **Build the topic catalog after every sync** (only needed with `TOPIC_CATALOG_ENABLED=true`). When something is not found, Genie offers nearby topics that it has checked it can answer. Those topics come from the catalog, built from the knowledge base by:

   ```
   cd backend
   python -m scripts.build_topic_catalog --dry-run   # lists the documents and estimates the Bedrock calls
   python -m scripts.build_topic_catalog             # builds, verifies and publishes (at most 100 Bedrock calls)
   ```

   It lists the documents in the data source, has a model propose topics from each one, drops near-duplicates by embedding similarity, and keeps only topics whose question the real answer pipeline answers. It writes them to the `genie_topic_catalog` DynamoDB table (created on the first run) and records which sync (ingestion job) they were checked against. Running backends pick up the new catalog within `TOPIC_CATALOG_REFRESH_SECS`. A backend started after a newer sync logs a warning until the catalog is rebuilt. `--max-calls` raises or lowers the call budget; candidates the budget cannot verify are left out.

   The credentials that run the script need, besides step 6: `bedrock:ListDataSources`, `bedrock:ListKnowledgeBaseDocuments` and `bedrock:ListIngestionJobs` on the knowledge base; `s3:GetObject` on the documents; `bedrock:InvokeModel` on Titan Text Embeddings V2; and `dynamodb:CreateTable`, `DescribeTable`, `GetItem`, `PutItem`, `Query`, `BatchWriteItem` and `DeleteItem` on `genie_topic_catalog`.
