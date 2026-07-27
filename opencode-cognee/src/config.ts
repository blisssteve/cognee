import * as fs from 'fs';
import * as path from 'path';
import * as os from 'os';

export type InjectionSearchType = 'CHUNKS' | 'SUMMARIES' | 'RAG_COMPLETION' | 'GRAPH_COMPLETION' | 'CHUNKS_LEXICAL' | 'TEMPORAL' | 'FEELING_LUCKY';

export type CogneeMode = 'local' | 'cloud';

export type CogneeSearchType =
  | 'GRAPH_COMPLETION'
  | 'GRAPH_COMPLETION_COT'
  | 'GRAPH_COMPLETION_CONTEXT_EXTENSION'
  | 'GRAPH_SUMMARY_COMPLETION'
  | 'RAG_COMPLETION'
  | 'TRIPLET_COMPLETION'
  | 'CHUNKS'
  | 'CHUNKS_LEXICAL'
  | 'SUMMARIES'
  | 'CYPHER'
  | 'NATURAL_LANGUAGE'
  | 'TEMPORAL'
  | 'CODING_RULES'
  | 'FEELING_LUCKY';

export type CogneePluginConfig = {
  mode?: CogneeMode;
  baseUrl?: string;
  apiKey?: string;
  username?: string;
  password?: string;
  datasetName?: string;
  datasetId?: string;
  sessionId?: string;
  enableSessions?: boolean;
  searchType?: CogneeSearchType;
  searchPrompt?: string;
  maxResults?: number;
  minScore?: number;
  autoRecall?: boolean;
  improveOnSessionEnd?: boolean;
  requestTimeoutMs?: number;
  ingestionTimeoutMs?: number;
};

const DEFAULT_CONFIG = {
  mode: 'local' as const,
  baseUrl: process.env.COGNEE_SERVICE_URL || 'http://localhost:8000',
  apiKey: process.env.COGNEE_API_KEY || '',
  username: 'default_user@example.com',
  password: 'default_password',
  // NOTE(local-override): local defaults preserve Steve's canonical main_dataset
  // UUID instead of upstream's `opencode_sessions`. Auth settings stay as API-key
  // + Bearer through the shared CogneeHttpClient.
  datasetName: 'main_dataset',
  datasetId: 'c56b7913-dc61-5364-8efb-5a0298e47582',
  sessionId: '',
  enableSessions: true,
  searchType: 'GRAPH_COMPLETION' as const,
  searchPrompt: '',
  maxResults: 5,
  minScore: 0.1,
  autoRecall: true,
  improveOnSessionEnd: true,
  requestTimeoutMs: 120_000,
  ingestionTimeoutMs: 300_000,
};

export function loadConfig(): CogneePluginConfig & {
  mode: 'local' | 'cloud';
  baseUrl: string;
  apiKey: string;
  username: string;
  password: string;
  datasetName: string;
  datasetId: string;
  sessionId: string;
  enableSessions: boolean;
  searchType: CogneeSearchType;
  searchPrompt: string;
  maxResults: number;
  minScore: number;
  autoRecall: boolean;
  improveOnSessionEnd: boolean;
  requestTimeoutMs: number;
  ingestionTimeoutMs: number;
} {
  try {
    const configDir = path.join(os.homedir(), '.config', 'opencode');
    const configPath = path.join(configDir, 'cognee.json');

    if (fs.existsSync(configPath)) {
      const configContent = fs.readFileSync(configPath, 'utf-8');
      const userConfig = JSON.parse(configContent);
      if (userConfig && typeof userConfig === 'object') {
        return { ...DEFAULT_CONFIG, ...userConfig };
      }
    }
  } catch (error) {
    console.warn('Failed to load Cognee config, using defaults:', error);
  }

  return { ...DEFAULT_CONFIG };
}

export function ensureConfigDir(): void {
  const configDir = path.join(os.homedir(), '.config', 'opencode');
  if (!fs.existsSync(configDir)) {
    fs.mkdirSync(configDir, { recursive: true });
  }

  const configPath = path.join(configDir, 'cognee.json');
  if (!fs.existsSync(configPath)) {
    fs.writeFileSync(configPath, JSON.stringify(DEFAULT_CONFIG, null, 2), 'utf-8');
  }
}
