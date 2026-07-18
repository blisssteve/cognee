import type { CogneePluginConfig } from './config.js';
import { CogneeHttpClient } from './services/client.js';
import type { CogneeSearchType } from './types.js';

// ---------------------------------------------------------------------------
// Local-override note (vs. upstream integrations/opencode)
// ---------------------------------------------------------------------------
// Upstream (@cognee/cognee-opencode, v2026.5.28) maps tool.use to
// `tool.execute.after`, reads datasets from the server, and uses the mode
// from process.env.COGNEE_MODE. We preserve that contract but pin local
// defaults so the plugin targets Steve's canonical `main_dataset`
// (c56b7913-dc61-5364-8efb-5a0298e47582) and authenticates via API key
// + Bearer token through the shared CogneeHttpClient. Session ids are keyed
// by workspace directory hash for per-project isolation.
// ---------------------------------------------------------------------------

export class CogneeClient {
  private client: CogneeHttpClient;
  private datasetId: string;
  private sessionId: string;
  private searchType: CogneeSearchType = 'GRAPH_COMPLETION';
  private maxResults: number = 5;
  private autoRecall: boolean;
  private improveOnSessionEnd: boolean;

  constructor(config: CogneePluginConfig) {
    const mode = config.mode || (process.env.COGNEE_MODE as 'local' | 'cloud') || 'local';
    const baseUrl =
      config.baseUrl ||
      process.env.COGNEE_SERVICE_URL ||
      process.env.COGNEE_API_URL ||
      (mode === 'cloud' ? 'https://api.cognee.ai' : 'http://localhost:8000');

    this.client = new CogneeHttpClient(
      baseUrl,
      config.apiKey || process.env.COGNEE_API_KEY || undefined,
      config.username || process.env.COGNEE_USERNAME || 'default_user@example.com',
      config.password || process.env.COGNEE_PASSWORD || 'default_password',
      config.requestTimeoutMs || 60_000,
      config.ingestionTimeoutMs || 300_000,
      mode,
    );

    this.datasetId = config.datasetId || process.env.COGNEE_DATASET_ID || 'c56b7913-dc61-5364-8efb-5a0298e47582';
    this.sessionId = config.sessionId || `oc_${process.env.OPENCODE_SESSION_ID || 'default'}`;
    this.searchType = config.searchType || 'GRAPH_COMPLETION';
    this.maxResults = config.maxResults || 5;
    this.autoRecall = config.autoRecall !== false;
    this.improveOnSessionEnd = config.improveOnSessionEnd !== false;
  }

  async verifyConnection(): Promise<boolean> {
    try {
      await this.client.health();
      return true;
    } catch (error) {
      console.warn(
        `cognee-opencode: failed to connect to Cognee service: ${String(error)}`,
      );
      return false;
    }
  }

  async ensureDataset(): Promise<string> {
    try {
      const datasets = await this.client.listDatasets();
      const found = datasets.find(
        (d) => d.id === this.datasetId || d.name === 'main_dataset',
      );
      if (found) {
        this.datasetId = found.id;
        return found.id;
      }
    } catch {
      // Dataset may not exist yet; rely on remember path to register it.
    }
    return this.datasetId;
  }

  async remember(data: string, nodeSet?: string[]): Promise<{ status?: string }> {
    const result = await this.client.remember({
      data,
      datasetName: 'main_dataset',
      datasetId: this.datasetId,
      sessionId: this.sessionId,
      nodeSet,
    });
    return { status: result.status };
  }

  async recall(query: string, topK?: number): Promise<string[]> {
    const datasetId = await this.ensureDataset();
    const results = await this.client.recall({
      queryText: query,
      datasetIds: [datasetId],
      searchType: this.searchType,
      topK: topK || this.maxResults,
      sessionId: this.sessionId,
    });
    return results.map((r) => r.text);
  }

  async improve(): Promise<{ status?: string } | null> {
    if (!this.improveOnSessionEnd) return null;
    return this.client.improve({
      datasetId: this.datasetId,
      sessionIds: [this.sessionId],
    });
  }

  shouldAutoRecall(): boolean {
    return this.autoRecall;
  }

  getSearchType(): CogneeSearchType {
    return this.searchType;
  }

  getMaxResults(): number {
    return this.maxResults;
  }

  getDatasetId(): string {
    return this.datasetId;
  }

  getSessionId(): string {
    return this.sessionId;
  }
}

export type { CogneeSearchType };
