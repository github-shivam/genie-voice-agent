# Creating the Bedrock Knowledge Base

1. **Model access.** In the AWS console, open Amazon Bedrock in your chosen region and request access to:
   - a Claude model for answering (you will use its model ID or inference-profile ID as `BEDROCK_MODEL_ID`),
   - Titan Text Embeddings V2 for embeddings.
2. **Documents.** Create an S3 bucket and upload your source files (PDF, DOCX, TXT, MD, HTML).
3. **Knowledge base.** Bedrock → Knowledge bases → Create knowledge base with vector store.
   - Data source: the S3 bucket from step 2.
   - Embeddings model: Titan Text Embeddings V2.
   - Vector store: quick create. OpenSearch Serverless has a minimum running cost; S3 Vectors is cheaper for development if your region supports it.
4. **Sync.** Open the data source and click **Sync**. Re-sync whenever documents change.
5. **Copy the Knowledge Base ID** into `KB_ID` in `backend/.env`.
6. **IAM permissions** for the credentials the backend uses:
   - `bedrock:Retrieve` on the knowledge base ARN,
   - `bedrock:InvokeModel` (used by Converse) on the model, or on the inference profile and the foundation models behind it.
7. **Tune retrieval.** If good questions come back as "not found", lower `MIN_RELEVANCE_SCORE`. If unrelated questions get answers, raise it. Test with a few questions from your documents and a few unrelated ones.
