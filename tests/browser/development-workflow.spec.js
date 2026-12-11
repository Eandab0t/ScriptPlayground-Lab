// @ts-check
// The full development workflow as a user performs it:
// create bot -> connect -> run -> prefix/slash/button/select/modal ->
// console -> edit -> save -> restart -> verify change -> JS + multi-file.
const { test, expect } = require("@playwright/test");
const fs = require("node:fs");
const path = require("node:path");

// A real workspace boot imports the bot's framework and syncs commands;
// the full create-edit-run-interact-restart journey exceeds the 30s default.
test.setTimeout(240_000);

let workspacePath = null;

test.afterEach(() => {
  if (workspacePath) fs.rmSync(workspacePath, { recursive: true, force: true });
  workspacePath = null;
});

const PYTHON_BOT_V1 = [
  "import discord",
  "from discord import app_commands",
  "from discord.ext import commands",
  "intents = discord.Intents.default()",
  "intents.message_content = True",
  "bot = commands.Bot(command_prefix='!', intents=intents)",
  "class Buttons(discord.ui.View):",
  "    @discord.ui.button(label='Press me')",
  "    async def press(self, interaction, button):",
  "        await interaction.response.send_message('clicked v1')",
  "class Menu(discord.ui.View):",
  "    @discord.ui.select(options=[discord.SelectOption(label='alpha', value='alpha'),",
  "                                discord.SelectOption(label='beta', value='beta')])",
  "    async def pick(self, interaction, select):",
  "        await interaction.response.send_message(f'picked {select.values[0]}')",
  "class Form(discord.ui.Modal, title='Form'):",
  "    answer = discord.ui.TextInput(label='Answer')",
  "    async def on_submit(self, interaction):",
  "        await interaction.response.send_message(f'form: {self.answer.value}')",
  "@bot.event",
  "async def on_ready():",
  "    print('WF_CONSOLE_MARKER ready')",
  "@bot.command()",
  "async def hello(ctx):",
  "    await ctx.send('hello v1')",
  "@bot.tree.command()",
  "async def greet(interaction):",
  "    await interaction.response.send_message('greet v1')",
  "@bot.tree.command()",
  "async def buttons(interaction):",
  "    await interaction.response.send_message(content='buttons view', view=Buttons())",
  "@bot.tree.command()",
  "async def menu(interaction):",
  "    await interaction.response.send_message(content='menu view', view=Menu())",
  "@bot.tree.command()",
  "async def form(interaction):",
  "    await interaction.response.send_modal(Form())",
  "async def main():",
  "    async with bot:",
  "        await bot.start('offline-simulated-token')",
  ""].join(String.fromCharCode(10));

const PYTHON_BOT_V2 = PYTHON_BOT_V1
  .replace("hello v1", "hello v2")
  .replace("clicked v1", "clicked v2");

async function createPythonWorkspace(name) {
  workspacePath = path.join(__dirname, "..", "..", "bots", name);
  fs.mkdirSync(workspacePath, { recursive: true });
  fs.writeFileSync(path.join(workspacePath, "bot.py"), PYTHON_BOT_V1);
  return name;
}

async function connectAndRun(page, workspaceName) {
  // The page loads the workspace list on boot. Wait for the list and for the
  // folder this test just made, and reload it if an in-flight boot response
  // replaces the options after they appear.
  await expect.poll(async () => {
    await page.evaluate(() => loadWorkspaces());
    return page.locator(`#workspace-select option[value="${workspaceName}"]`).count();
  }, { timeout: 60000, message: `workspace ${workspaceName} did not appear in the workspace list` }).toBe(1);
  await page.locator("#workspace-select:not(:disabled)").waitFor({ timeout: 60000 });
  await page.locator("#workspace-select").selectOption(workspaceName);
  await page.locator("#btn-connect").click();
  await page.getByRole("button", { name: "▶ Run", exact: true }).click();
  await page.locator("#run-stats").filter({ hasText: "slash commands" }).waitFor({ timeout: 90000 });
}

async function sendComposer(page, text) {
  const composer = page.locator("#composer-input");
  await composer.click();
  await composer.fill(text);
  await composer.press("Enter");
}

async function runSlash(page, name) {
  const composer = page.locator("#composer-input");
  await composer.click();
  await composer.pressSequentially("/" + name);
  const item = page.locator("#palette .palette-item").first();
  await item.waitFor({ timeout: 8000 });
  await item.click();
  await page.locator("#cmd-send").click();
}

test("python workflow: run, prefix, slash, button, select, modal, console, edit, restart", async ({ page }) => {
  const name = await createPythonWorkspace(`wf-py-${process.pid}-${Date.now()}`);
  const workspacesLoaded = page.waitForResponse((r) => r.url().endsWith("/api/workspaces"));
  await page.goto("/");
  await expect(page.locator("#composer-input")).toBeVisible();
  await workspacesLoaded;
  await connectAndRun(page, name);

  // prefix command
  await sendComposer(page, "!hello");
  await page.locator(".msg").filter({ hasText: "hello v1" }).last()
    .waitFor({ timeout: 20000 });

  // slash command via the palette
  await runSlash(page, "greet");
  await page.locator(".msg").filter({ hasText: "greet v1" }).last()
    .waitFor({ timeout: 20000 });

  // button interaction
  await runSlash(page, "buttons");
  const buttonMessage = page.locator(".msg").filter({ hasText: "buttons view" }).last();
  await buttonMessage.waitFor({ timeout: 20000 });
  await buttonMessage.locator("button", { hasText: "Press me" }).click();
  await page.locator(".msg").filter({ hasText: "clicked v1" }).last()
    .waitFor({ timeout: 20000 });

  // select menu interaction
  await runSlash(page, "menu");
  const menuMessage = page.locator(".msg").filter({ hasText: "menu view" }).last();
  await menuMessage.waitFor({ timeout: 20000 });
  await menuMessage.locator("select").selectOption("beta");
  await page.locator(".msg").filter({ hasText: "picked beta" }).last()
    .waitFor({ timeout: 20000 });

  // modal interaction
  await runSlash(page, "form");
  await page.locator("#modal-overlay.open").waitFor({ timeout: 10000 });
  await page.locator("#modal-body input").fill("hi from the modal");
  await page.locator("#modal-ok").click();
  await page.locator(".msg").filter({ hasText: "form: hi from the modal" }).last()
    .waitFor({ timeout: 20000 });

  // console output from the bot
  await expect(page.locator("#console-body")).toContainText("WF_CONSOLE_MARKER", { timeout: 10000 });

  // edit the code, save, restart, verify the changed command
  await page.locator("#code").fill(PYTHON_BOT_V2);
  await page.locator("#btn-save").click();
  await page.locator("#btn-restart").click();
  await page.locator("#run-stats").filter({ hasText: "restarted" }).waitFor({ timeout: 30000 });
  await page.getByRole("button", { name: "▶ Run", exact: true }).click();
  await page.locator("#run-stats").filter({ hasText: "slash commands" }).waitFor({ timeout: 90000 });
  await sendComposer(page, "!hello");
  await page.locator(".msg").filter({ hasText: "hello v2" }).last()
    .waitFor({ timeout: 20000 });
  await runSlash(page, "buttons");
  const v2Buttons = page.locator(".msg").filter({ hasText: "buttons view" }).last();
  await v2Buttons.waitFor({ timeout: 20000 });
  await v2Buttons.locator("button", { hasText: "Press me" }).click();
  await page.locator(".msg").filter({ hasText: "clicked v2" }).last()
    .waitFor({ timeout: 20000 });
});

test("javascript workflow: run, slash, reply, edit, restart", async ({ page }) => {
  const name = `wf-js-${process.pid}-${Date.now()}`;
  workspacePath = path.join(__dirname, "..", "..", "bots", name);
  fs.mkdirSync(workspacePath, { recursive: true });
  fs.writeFileSync(path.join(workspacePath, "package.json"), JSON.stringify({
    name: "wf-js", dependencies: { "discord.js": "^14" },
  }));
  fs.writeFileSync(path.join(workspacePath, "index.js"), [
    "const { Client, Events, GatewayIntentBits, SlashCommandBuilder, REST, Routes } = require('discord.js');",
    "const client = new Client({ intents: [GatewayIntentBits.Guilds] });",
    "client.on(Events.ClientReady, async () => {",
    "  const body = [new SlashCommandBuilder().setName('ping').setDescription('v1 ping')].map(c => c.toJSON());",
    "  const rest = new REST().setToken('offline-simulated-token');",
    "  await rest.put(Routes.applicationCommands('600000000000000001', '600000000000000001'), { body });",
    "  console.log('JS_CONSOLE_MARKER ready');",
    "});",
    "client.on(Events.InteractionCreate, async (interaction) => {",
    "  if (!interaction.isChatInputCommand()) return;",
    "  await interaction.reply('pong v1');",
    "});",
    "client.login('offline-simulated-token');",
    ""].join(String.fromCharCode(10)));

  const workspacesLoaded = page.waitForResponse((r) => r.url().endsWith("/api/workspaces"));
  await page.goto("/");
  await expect(page.locator("#composer-input")).toBeVisible();
  await workspacesLoaded;
  await connectAndRun(page, name);

  await runSlash(page, "ping");
  await page.locator(".msg").filter({ hasText: "pong v1" }).last()
    .waitFor({ timeout: 20000 });

  // edit + restart: bump the reply to v2
  await page.locator("#code").fill(fs.readFileSync(path.join(workspacePath, "index.js"), "utf8")
    .replace("pong v1", "pong v2").replace("v1 ping", "v2 ping"));
  await page.locator("#btn-save").click();
  await page.locator("#btn-restart").click();
  await page.locator("#run-stats").filter({ hasText: "restarted" }).waitFor({ timeout: 30000 });
  await page.getByRole("button", { name: "▶ Run", exact: true }).click();
  await page.locator("#run-stats").filter({ hasText: "slash commands" }).waitFor({ timeout: 90000 });
  await runSlash(page, "ping");
  await page.locator(".msg").filter({ hasText: "pong v2" }).last()
    .waitFor({ timeout: 20000 });
});

test("multi-file javascript workflow: loader + commands folder", async ({ page }) => {
  const name = `wf-js-multi-${process.pid}-${Date.now()}`;
  workspacePath = path.join(__dirname, "..", "..", "bots", name);
  fs.mkdirSync(path.join(workspacePath, "commands"), { recursive: true });
  fs.writeFileSync(path.join(workspacePath, "package.json"), JSON.stringify({
    name: "wf-js-multi", dependencies: { "discord.js": "^14" },
  }));
  fs.writeFileSync(path.join(workspacePath, "index.js"), [
    "const fs = require('node:fs');",
    "const path = require('node:path');",
    "const { Client, Collection, Events, GatewayIntentBits, REST, Routes } = require('discord.js');",
    "const client = new Client({ intents: [GatewayIntentBits.Guilds] });",
    "client.commands = new Collection();",
    "const commandsPath = path.join(__dirname, 'commands');",
    "for (const file of fs.readdirSync(commandsPath).filter(f => f.endsWith('.js'))) {",
    "  const command = require(path.join(commandsPath, file));",
    "  client.commands.set(command.data.name, command);",
    "}",
    "client.on(Events.ClientReady, async () => {",
    "  const body = client.commands.map(c => c.data.toJSON());",
    "  const rest = new REST().setToken('offline-simulated-token');",
    "  await rest.put(Routes.applicationCommands('600000000000000001', '600000000000000001'), { body });",
    "});",
    "client.on(Events.InteractionCreate, async (interaction) => {",
    "  if (!interaction.isChatInputCommand()) return;",
    "  const command = client.commands.get(interaction.commandName);",
    "  if (command) await command.execute(interaction);",
    "});",
    "client.login('offline-simulated-token');",
    ""].join(String.fromCharCode(10)));
  fs.writeFileSync(path.join(workspacePath, "commands", "hello.js"), [
    "const { SlashCommandBuilder } = require('discord.js');",
    "module.exports = {",
    "  data: new SlashCommandBuilder().setName('hello').setDescription('multi-file hello'),",
    "  async execute(interaction) { await interaction.reply('hello from the commands folder'); },",
    "};",
    ""].join(String.fromCharCode(10)));

  const workspacesLoaded = page.waitForResponse((r) => r.url().endsWith("/api/workspaces"));
  await page.goto("/");
  await expect(page.locator("#composer-input")).toBeVisible();
  await workspacesLoaded;
  await connectAndRun(page, name);

  await runSlash(page, "hello");
  await page.locator(".msg").filter({ hasText: "hello from the commands folder" }).last()
    .waitFor({ timeout: 20000 });
});
