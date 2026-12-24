import { createHash } from 'node:crypto';
import { closeSync, constants, fsyncSync, openSync, writeSync } from 'node:fs';

const MAX_JOURNAL_BYTES = 16 * 1024 * 1024;
const TOOLS = new Set([
  'byq_agent_context', 'byq_research_get', 'byq_research_stage_input_get',
  'byq_backtest_task_get', 'byq_backtest_analysis_get',
]);
const keys = value => Object.keys(value).sort().join(',');
const canonical = value => Array.isArray(value) ? `[${value.map(canonical).join(',')}]`
  : value !== null && typeof value === 'object'
    ? `{${Object.keys(value).sort().map(k => `${JSON.stringify(k)}:${canonical(value[k])}`).join(',')}}`
    : JSON.stringify(value);

// The trusted Adapter binds this configuration to one admitted judgment root.
export function createJudgmentGuard(config, append) {
  if (!config || keys(config) !==
      'allowed_tools,call_identity,journal_path,max_tool_calls,options_revision,profile_sha256,root_run_id,schema_version'
      || config.schema_version !== 'byq-judgment-tool-guard.v1'
      || !/^byq-judgment-[0-9a-f]{32}$/.test(config.call_identity)
      || !/^[0-9a-f]{32}$/.test(config.root_run_id)
      || typeof config.journal_path !== 'string' || !config.journal_path.startsWith('/')
      || !Number.isSafeInteger(config.options_revision) || config.options_revision < 0
      || (config.max_tool_calls !== null &&
        (!Number.isSafeInteger(config.max_tool_calls) || config.max_tool_calls < 1))
      || !Array.isArray(config.allowed_tools) || !config.allowed_tools.length
      || new Set(config.allowed_tools).size !== config.allowed_tools.length
      || config.allowed_tools.some(tool => !TOOLS.has(tool)) || typeof append !== 'function') {
    throw new Error('BYQ_JUDGMENT_GUARD_INVALID');
  }
  const binding = { ...config };
  delete binding.profile_sha256;
  if (createHash('sha256').update(canonical(binding)).digest('hex') !== config.profile_sha256) {
    throw new Error('BYQ_JUDGMENT_GUARD_INVALID');
  }
  let count = 0;
  let blocked = null;
  return {
    beforeExecute(exec) {
      const name = typeof exec?.name === 'string' ? exec.name.slice(0, 192) : '';
      if (blocked) return { kind: 'deny', reason: blocked };
      const tool = name.startsWith('mcp__byq__') ? name.slice('mcp__byq__'.length) : '';
      const reason = exec?.signal?.aborted ? 'BYQ_JUDGMENT_CANCELLED'
        : !config.allowed_tools.includes(tool) ? 'BYQ_JUDGMENT_TOOL_UNQUALIFIED'
        : config.max_tool_calls !== null && count >= config.max_tool_calls
          ? 'BYQ_JUDGMENT_TOOL_LIMIT' : null;
      if (reason) {
        blocked = reason;
        try { append({ phase: 'blocked', reason, tool_name: name }); } catch { /* fail closed */ }
        return { kind: 'deny', reason };
      }
      try {
        append({ phase: 'tool', call: count + 1, tool_name: name });
      } catch {
        blocked = 'BYQ_JUDGMENT_TOOL_STORAGE_FAILED';
        return { kind: 'deny', reason: blocked };
      }
      count++;
      return { kind: 'allow', call: count };
    },
  };
}

export const name = 'byq-judgment-tool-guard';
export const inject = ['tools'];

export function apply(ctx, config) {
  let fd;
  let bytes = 0;
  const append = row => {
    const data = Buffer.from(JSON.stringify(row) + '\n');
    if (bytes + data.length > MAX_JOURNAL_BYTES) throw new Error('guard journal is full');
    let offset = 0;
    while (offset < data.length) {
      const written = writeSync(fd, data, offset, data.length - offset);
      if (written <= 0) throw new Error('guard journal write failed');
      offset += written;
    }
    fsyncSync(fd);
    bytes += data.length;
  };
  const guard = createJudgmentGuard(config, append);
  fd = openSync(config.journal_path, constants.O_WRONLY | constants.O_CREAT |
    constants.O_EXCL | constants.O_NOFOLLOW, 0o600);
  try {
    append({ phase: 'ready', profile_sha256: config.profile_sha256 });
    ctx.effect(() => () => closeSync(fd));
    ctx.on('tools/pre-execute', async (exec, next) => {
      const decision = guard.beforeExecute(exec);
      return decision.kind === 'deny' ? decision : next();
    });
  } catch (error) {
    closeSync(fd);
    throw error;
  }
}
