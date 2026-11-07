/**
 * Destructive-operation guard.
 *
 * Subscribes to the global `tools/pre-execute` waterfall. Before a shell tool
 * (bash / pwsh / persistent variants) dispatches, it inspects the command text
 * and turns destructive operations into an `ask` decision, so the approval
 * answerers (the Web composer takeover) give the user a confirm prompt.
 *
 * `ask` fails closed: when no approval answerer is available the call becomes
 * a denial instead of running.
 */

const SHELL_TOOLS = new Set(['bash', 'pwsh', 'bash_persistent', 'pwsh_persistent'])
const SHELL_WORDS = new Set(['sudo', 'command', 'exec', 'builtin'])
const ENV_ASSIGN = /^[A-Za-z_][A-Za-z0-9_]*=/

const DEFAULTS = {
  mode: 'ask',            // 'ask' | 'deny'
  askPlainDelete: true,   // plain `rm file` asks too; false only for recursive/forced deletes
  extraPatterns: [],      // additional regex source strings, matched against the whole command
  commandPreviewChars: 180,
}

/** Validate and merge the row config; bad values fail loudly at activation. */
export function normalizeConfig(config) {
  if (config === undefined || config === null) return finalize({ ...DEFAULTS })
  if (typeof config !== 'object' || Array.isArray(config)) {
    throw new TypeError('destructive-op-guard: config must be an object')
  }
  const settings = { ...DEFAULTS, ...config }
  if (settings.mode !== 'ask' && settings.mode !== 'deny') {
    throw new TypeError("destructive-op-guard: mode must be 'ask' or 'deny'")
  }
  if (typeof settings.askPlainDelete !== 'boolean') {
    throw new TypeError('destructive-op-guard: askPlainDelete must be a boolean')
  }
  if (!Array.isArray(settings.extraPatterns) || settings.extraPatterns.some(source => typeof source !== 'string')) {
    throw new TypeError('destructive-op-guard: extraPatterns must be an array of regex source strings')
  }
  if (!Number.isInteger(settings.commandPreviewChars) || settings.commandPreviewChars < 20) {
    throw new TypeError('destructive-op-guard: commandPreviewChars must be an integer >= 20')
  }
  return finalize(settings)
}

function finalize(settings) {
  const extraRegexes = settings.extraPatterns.map(source => {
    try {
      return new RegExp(source)
    } catch (error) {
      throw new TypeError(`destructive-op-guard: invalid extraPatterns regex ${source}: ${error.message}`)
    }
  })
  return { ...settings, extraRegexes }
}

function label(id, zh, en) {
  return { id, zh, en }
}

function baseName(token) {
  const slash = Math.max(token.lastIndexOf('/'), token.lastIndexOf('\\'))
  return slash >= 0 ? token.slice(slash + 1) : token
}

function tokensOf(segment) {
  return segment.trim().split(/\s+/).filter(Boolean)
}

function stripDecoration(tokens) {
  let index = 0
  while (index < tokens.length) {
    const token = tokens[index]
    if (ENV_ASSIGN.test(token) || SHELL_WORDS.has(token)) {
      index += 1
      continue
    }
    break
  }
  return tokens.slice(index)
}

function flagsOf(tokens) {
  return tokens.filter(token => token.length > 1 && token.startsWith('-') && token !== '--')
}

function hasLong(tokens, name) {
  return tokens.includes(`--${name}`)
}

function hasShort(tokens, letter) {
  return flagsOf(tokens).some(token => !token.startsWith('--') && token.slice(1).includes(letter))
}

function nestedScript(rest) {
  const index = rest.findIndex(token => token.length > 1 && token.startsWith('-') && !token.startsWith('--') && token.slice(1).includes('c'))
  if (index < 0) return undefined
  return rest.slice(index + 1).join(' ').replace(/^['"]|['"]$/g, '')
}

function gitRule(rest) {
  const subcommand = rest.find(token => !token.startsWith('-'))
  if (subcommand === undefined) return null
  switch (subcommand) {
    case 'push':
      if (hasLong(rest, 'force') || hasShort(rest, 'f')) {
        return label('git-push-force', '强制推送 (git push --force)', 'forced git push (git push --force)')
      }
      return null
    case 'clean':
      if (hasLong(rest, 'force') || hasShort(rest, 'f')) {
        return label('git-clean', '清理未跟踪文件 (git clean -f)', 'git clean removing untracked files')
      }
      return null
    case 'reset':
      if (hasLong(rest, 'hard')) {
        return label('git-reset-hard', '硬重置 (git reset --hard)', 'hard reset (git reset --hard)')
      }
      return null
    case 'branch':
      if (hasShort(rest, 'D') || hasLong(rest, 'delete')) {
        return label('git-branch-delete', '删除分支 (git branch -D)', 'branch deletion (git branch -D)')
      }
      return null
    case 'rm':
      return label('git-rm', '从工作区删除文件 (git rm)', 'removing tracked files (git rm)')
    default:
      return null
  }
}

function detectSegment(segment, settings, depth) {
  const tokens = stripDecoration(tokensOf(segment))
  if (tokens.length === 0) return null
  const head = baseName(tokens[0])
  const rest = tokens.slice(1)

  if (['bash', 'sh', 'zsh', 'ksh'].includes(head)) {
    const script = nestedScript(rest)
    if (script && depth < 2) {
      const nested = detectCommand(script, settings, depth + 1)
      if (nested) return nested
    }
    return null
  }

  switch (head) {
    case 'rm': {
      const recursive = hasShort(rest, 'r') || hasShort(rest, 'R') || hasLong(rest, 'recursive')
      const forced = hasShort(rest, 'f') || hasLong(rest, 'force')
      if (recursive || forced) return label('rm-destructive', '递归或强制删除 (rm)', 'recursive or forced delete (rm)')
      if (settings.askPlainDelete) return label('rm-plain', '删除文件 (rm)', 'file deletion (rm)')
      return null
    }
    case 'rmdir':
      return label('rmdir', '删除目录 (rmdir)', 'directory removal (rmdir)')
    case 'unlink':
      return label('unlink', '删除文件 (unlink)', 'file removal (unlink)')
    case 'shred':
      return label('shred', '不可恢复地擦除文件 (shred)', 'irreversible file shredding (shred)')
    case 'truncate':
      return label('truncate', '截断文件 (truncate)', 'file truncation (truncate)')
    case 'find':
      if (rest.includes('-delete')) return label('find-delete', '批量删除 (find -delete)', 'bulk deletion (find -delete)')
      return null
    case 'dd':
      if (rest.some(token => token.startsWith('of='))) return label('dd', '裸设备写入 (dd of=...)', 'raw device write (dd of=...)')
      return null
    case 'mkfs':
      return label('mkfs', '格式化文件系统 (mkfs)', 'filesystem formatting (mkfs)')
    default:
      if (/^mkfs\./.test(head)) return label('mkfs', '格式化文件系统 (mkfs)', 'filesystem formatting (mkfs)')
      if (head === 'git') return gitRule(rest)
      return null
  }
}

/** Find the first destructive hit in one command string, or null. */
export function detectCommand(command, settings, depth = 0) {
  if (typeof command !== 'string' || command.trim() === '') return null
  const normalized = command.replace(/\\\r?\n/g, ' ')
  for (const regex of settings.extraRegexes) {
    if (regex.test(normalized)) return label('custom', '自定义规则', 'custom rule')
  }
  for (const segment of normalized.split(/(?:&&|\|\||[;&|\n])/)) {
    const hit = detectSegment(segment, settings, depth)
    if (hit) return hit
  }
  return null
}

function describe(hit, command, settings) {
  const preview = command.replace(/\s+/g, ' ').trim().slice(0, settings.commandPreviewChars)
  return {
    zh: `检测到${hit.zh}：${preview}`,
    en: `Destructive operation detected (${hit.en}): ${preview}`,
  }
}

export function apply(ctx, config) {
  const settings = normalizeConfig(config)
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (typeof exec.name !== 'string' || !SHELL_TOOLS.has(exec.name)) return next()
    const args = exec.arguments
    const command = args && typeof args === 'object' && typeof args.command === 'string' ? args.command : undefined
    if (command === undefined || command.trim() === '') return next()
    const hit = detectCommand(command, settings)
    if (hit === null) return next()
    const text = describe(hit, command, settings)
    if (settings.mode === 'deny') {
      return { kind: 'deny', reason: text.en, info: { name: 'DESTRUCTIVE_OP_GUARD', code: 'DESTRUCTIVE_OP', reason: hit.id } }
    }
    return {
      kind: 'ask',
      reason: `${text.zh}，请确认后再执行。`,
      displayReason: {
        en: `${text.en}. Confirm before it runs.`,
        zh: `${text.zh}，请确认是否执行。`,
      },
    }
  })
}
