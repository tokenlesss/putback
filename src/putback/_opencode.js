// An undo point for every prompt you give OpenCode, made by putback. It is for this computer only.
// To stop it: putback setup opencode --remove (and --everywhere, if this file is in your home folder)
import { spawn, spawnSync } from "node:child_process"
import { fileURLToPath } from "node:url"

const command = [] // putback hook
const everywhere = command.includes("--everywhere")

// One OpenCode can have several projects open.
function putback(folder, opencode) {
  const project = everywhere ? folder : fileURLToPath(new URL("../..", import.meta.url))
  // OpenCode loads this file again when its settings change, also while an agent is at work. This outlives that.
  const key = Symbol.for(`putback ${everywhere ? "everywhere " : ""}${project}`)
  const state = (globalThis[key] ??= { chats: new Map(), last: Promise.resolve(), heard: Promise.resolve() })
  const chats = state.chats

  function run(event) {
    return new Promise((resolve) => {
      let out = ""
      const failed = (why) => resolve({ systemMessage: `putback can't make an undo point here. ${why}` })
      // detached: what is going on is still finished when OpenCode closes. On Windows that is so anyway.
      const detached = process.platform !== "win32"
      const child = spawn(command[0], command.slice(1), { stdio: ["pipe", "pipe", "ignore"], detached, windowsHide: true })
      const timer = setTimeout(() => failed("It took more than 2 minutes."), 120_000)
      child.on("error", (error) => failed(error.message))
      child.on("close", () => {
        clearTimeout(timer)
        try {
          resolve(out.trim() ? JSON.parse(out) : {})
        } catch {
          resolve({})
        }
      })
      child.stdout.on("data", (part) => (out += part))
      child.stdin.on("error", () => {})
      child.stdin.end(JSON.stringify({ agent: "opencode", cwd: project, ...event }))
    })
  }

  // One after the other, so that a prompt starts when the one before it has been dealt with.
  function tell(name, id, more) {
    state.last = state.last.then(() => run({ hook_event_name: name, session_id: id, ...more }))
    return state.last.then((answer) => ({ said: answer.systemMessage, told: answer.hookSpecificOutput?.additionalContext }))
  }

  // A helper agent has a session of its own. Its work belongs to the chat that started it.
  async function chatOf(session) {
    let id = session
    for (let parent; (parent = await opencode.parentOf(id).catch(() => undefined)); ) id = parent
    if (!chats.has(id)) chats.set(id, { id, working: new Set(), asking: 0, prompts: 0, timer: undefined })
    return Object.assign(chats.get(id), { say: (text) => opencode.say(id, text).catch(() => {}) })
  }

  async function begin(chat, prompt) {
    const said = []
    chat.asking += 1
    clearTimeout(chat.timer)
    chat.timer = undefined
    if (!chat.prompts++) said.push((await tell("SessionStart", chat.id, { source: "startup" })).said) // What was open when OpenCode was closed.
    const answer = await tell("UserPromptSubmit", chat.id, { prompt })
    chat.asking -= 1
    return { said: [...said, answer.said].filter(Boolean).join("\n"), told: answer.told }
  }

  // The main agent can end while a helper is still at work, and go on when the helper reports back. So when one of them ends,
  // look again in a moment: the undo point ends when nobody is at work any more.
  function hear(session, atWork) {
    state.heard = state.heard.then(async () => {
      const chat = await chatOf(session)
      if (atWork) return void chat.working.add(session)
      if (!chat.working.delete(session) || !chat.prompts || chat.asking) return // A prompt that is waiting starts the agent again.
      clearTimeout(chat.timer)
      chat.timer = setTimeout(() => settle(chat), 500)
    })
  }

  function settle(chat) {
    clearTimeout(chat.timer)
    chat.timer = undefined
    if (!chat.asking && !chat.working.size) tell("Stop", chat.id).then(({ said }) => said && chat.say(said))
  }

  async function close() {
    await state.heard
    for (const chat of chats.values()) if (chat.timer) settle(chat)
    await state.last
  }

  // OpenCode is closed while an agent is at work: that ends the prompt too. Nothing can wait any more at this point.
  function leave() {
    for (const chat of chats.values()) {
      if (!chat.prompts || !(chat.working.size || chat.timer)) continue
      const input = JSON.stringify({ agent: "opencode", cwd: project, hook_event_name: "SessionEnd", session_id: chat.id })
      spawnSync(command[0], command.slice(1), { input, stdio: ["pipe", "ignore", "ignore"], windowsHide: true, timeout: 10_000 })
    }
  }
  if (state.leave) process.off("exit", state.leave)
  process.on("exit", (state.leave = leave))

  return { chatOf, begin, hear, close }
}

export default {
  id: everywhere ? "putback-everywhere" : "putback", // Of two with the same name, OpenCode takes only one.

  // OpenCode 2
  async setup(ctx) {
    const commands = new Map()
    const opencode = {
      parentOf: async (sessionID) => (await ctx.session.get({ sessionID })).parentID,
      say: (sessionID, text) => ctx.session.synthetic({ sessionID, text, description: text, resume: false }),
    }
    const { chatOf, begin, hear, close } = putback(ctx.location?.directory ?? process.cwd(), opencode)
    await ctx.session.hook("prompt", async ({ sessionID, prompt }) => {
      const chat = await chatOf(sessionID)
      if (chat.id !== sessionID && chat.working.size) return // From the main agent to its helper, not from a person.
      const { said, told } = await begin(chat, prompt.text)
      if (said) await chat.say(said)
      if (told) await opencode.say(sessionID, told).catch(() => {})
    })
    // So that a putback command of the agent knows which chat it is in.
    await ctx.tool.hook("execute.before", async (event) => {
      if (event.input?.command) commands.set(event.input.command, (await chatOf(event.sessionID)).id)
    })
    await ctx.shell.hook("create.before", (event) => {
      if (commands.has(event.command)) event.env.PUTBACK_CHAT = commands.get(event.command)
      commands.delete(event.command)
    })
    const stop = new AbortController()
    const listen = async () => {
      const types = ["started", "succeeded", "failed", "interrupted"].map((how) => `session.execution.${how}`)
      for await (const event of ctx.event.subscribe({ types, signal: stop.signal })) hear(event.data.sessionID, event.type === types[0])
    }
    listen().catch(() => {})
    return async () => {
      stop.abort()
      await close()
    }
  },

  // OpenCode 1
  async server({ client, directory }) {
    const opencode = {
      parentOf: async (id) => (await client.session.get({ path: { id } })).data?.parentID,
      say: (_, message) => client.tui.showToast({ body: { title: "putback", message, variant: "info", duration: 15_000 } }),
    }
    const { chatOf, begin, hear, close } = putback(directory, opencode)
    return {
      "chat.message": async ({ sessionID }, { message, parts }) => {
        const chat = await chatOf(sessionID)
        if (chat.id !== sessionID && chat.working.size) return
        const { said, told } = await begin(chat, parts.find((part) => part.type === "text" && !part.synthetic)?.text)
        if (said) await chat.say(said)
        if (told) parts.push({ id: `${parts.at(-1)?.id ?? "prt_"}putback`, sessionID, messageID: message.id, type: "text", text: told, synthetic: true })
      },
      "shell.env": async ({ sessionID }, { env }) => {
        if (sessionID) env.PUTBACK_CHAT = (await chatOf(sessionID)).id
      },
      event: async ({ event }) => {
        if (event.type === "session.status") hear(event.properties.sessionID, event.properties.status.type !== "idle")
      },
      dispose: close,
    }
  },
}
