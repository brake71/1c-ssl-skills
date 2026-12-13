import { readFileSync, realpathSync, statSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

// ponytail: only consumer README and staged Markdown. Add explicit fixture files
// when a corpus actually needs them; never expose the default filesystem tools.
export default function (pi: ExtensionAPI) {
	pi.registerTool({
		name: "read", // Pi shows skill discovery only when read or bash is available.
		promptSnippet: "Read an allowed eval fixture or skill file.",
		label: "Read eval fixture",
		description: "Read an eval fixture or skill text file by absolute or consumer-relative path, optionally selecting lines. Use this instead of shell readers.",
		parameters: Type.Object({
			path: Type.String(),
			offset: Type.Optional(Type.Integer({ minimum: 1 })),
			limit: Type.Optional(Type.Integer({ minimum: 1 })),
		}),
		async execute(_id, { path, offset = 1, limit = 1000 }, _signal, _update, ctx) {
			const root = realpathSync(ctx.cwd);
			const target = resolve(root, path);
			const skill = process.env.BSP_EVAL_STAGED_SKILL;
			const reference = skill && resolve(skill, "references");
			const allowed = target === join(root, "README.md") || (skill && (
				target === join(skill, "SKILL.md") ||
				(dirname(target) === reference && /^[\w-]+\.md$/.test(basename(target)))
			));
			if (!allowed || realpathSync(target) !== target) throw new Error("Path is outside the eval read allowlist");
			const info = statSync(target);
			if (!info.isFile() || info.size > 256 * 1024) throw new Error("Not a supported eval text file");
			const lines = readFileSync(target, "utf8").split("\n");
			const text = lines.slice(offset - 1, offset - 1 + limit).join("\n");
			return { content: [{ type: "text", text }], details: { path: target } };
		},
	});
}
