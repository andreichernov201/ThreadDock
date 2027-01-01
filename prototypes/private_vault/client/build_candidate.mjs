import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
    copyFile,
    lstat,
    mkdir,
    mkdtemp,
    readFile,
    realpath,
    rm,
    writeFile,
} from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import {
    basename,
    dirname,
    isAbsolute,
    join,
    relative,
    resolve,
    sep,
} from "node:path";
import { fileURLToPath } from "node:url";

const CLIENT = fileURLToPath(new URL(".", import.meta.url));
const REPOSITORY = resolve(CLIENT, "../../..");
const ENTRY = "vault_client.mjs";
const OUTPUT = "vault-client.mjs";
const LICENSES = "licenses.txt";
const CSP =
    "default-src 'none'; script-src 'self'; connect-src 'self'; object-src 'none'; " +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'";
const SHARED_ARCHIVE_TEXT = "archive_texts.js";
const MODULES = [
    SHARED_ARCHIVE_TEXT,
    "account_keys.mjs",
    "attachment_http.mjs",
    "browser/account_pin.mjs",
    "browser/account_settings.mjs",
    "browser/archive_data.mjs",
    "browser/archive_diff.mjs",
    "browser/archive_icons.mjs",
    "browser/archive_scan.mjs",
    "browser/archive_metrics.mjs",
    "browser/archive_dashboard.mjs",
    "browser/archive_transfer.mjs",
    "browser/archive_ui.mjs",
    "browser/candidate.mjs",
    "browser/candidate_launch.mjs",
    "browser/candidate_media.mjs",
    "browser/candidate_text.mjs",
    "browser/privacy.mjs",
    "browser/prepared_preview.mjs",
    "browser/timeline.mjs",
    "browser/webcrypto.mjs",
    "device_keys.mjs",
    "envelope.mjs",
    "hpke_vault.mjs",
    "ordinary_history.mjs",
    "stats_cache.mjs",
    "paired_http.mjs",
    "paired_proof.mjs",
    "paired_proof_wire.mjs",
    "paired_session.mjs",
    "private_keyset.mjs",
    "read_attachment.mjs",
    "recovery_bundle.mjs",
    "recovery_file.mjs",
    "timeline.mjs",
    "timeline_entry.mjs",
    "timeline_http.mjs",
    "timeline_page.mjs",
    ENTRY,
    "vault_format.mjs",
    "vault_http.mjs",
    "vault_wire.mjs",
];

function checksum(bytes, encoding = "hex") {
    return createHash("sha256").update(bytes).digest(encoding);
}

function fileReceipt(bytes) {
    return {
        bytes: bytes.length,
        sha256: checksum(bytes),
        integrity: `sha256-${checksum(bytes, "base64")}`,
    };
}

async function newDestination(argument) {
    if (!argument) {
        throw new Error("Specify a new output directory outside this checkout");
    }
    const requested = resolve(argument);
    const target = join(
        await realpath(dirname(requested)),
        basename(requested),
    );
    const inside = relative(await realpath(REPOSITORY), target);
    if (
        !inside ||
        (!isAbsolute(inside) && inside !== ".." &&
            !inside.startsWith(`..${sep}`))
    ) {
        throw new Error(
            "The inactive candidate must stay outside the checkout",
        );
    }
    if (
        await lstat(target).then(() => true, (error) => {
            if (error.code === "ENOENT") return false;
            throw error;
        })
    ) throw new Error("The output directory already exists");
    return target;
}

function readLock(bytes) {
    const lock = JSON.parse(bytes.toString("utf8"));
    if (lock.lockfileVersion !== 3) throw new Error("Expected npm lockfile v3");
    const locked = new Map();
    for (const [file, info] of Object.entries(lock.packages)) {
        if (!file) continue;
        const url = new URL(info.resolved);
        if (
            !/^node_modules\/(?:@[\w.-]+\/)?[\w.-]+$/.test(file) ||
            url.origin !== "https://registry.npmjs.org" || url.username ||
            url.password ||
            !/^sha512-[A-Za-z0-9+/]+={0,2}$/.test(info.integrity)
        ) {
            throw new Error(
                "The candidate requires integrity-locked npm tarballs",
            );
        }
        locked.set(file, info);
    }
    return locked;
}

async function stageSources(work) {
    await mkdir(join(work, "browser"));
    const base = await realpath(CLIENT);
    for (const file of [...MODULES, "package.json", "package-lock.json"]) {
        const source = file === SHARED_ARCHIVE_TEXT
            ? join(REPOSITORY, "archive", "web", "texts.js")
            : join(base, file);
        if (
            !(await lstat(source)).isFile() ||
            await realpath(source) !== source
        ) {
            throw new Error(`The build input is not a regular file: ${file}`);
        }
        await copyFile(source, join(work, file));
    }
}

async function compile(work, locked) {
    const cli = process.env.npm_execpath;
    if (!cli || process.env.ESBUILD_BINARY_PATH) {
        throw new Error(
            "Run npm run build:candidate without an esbuild binary override",
        );
    }
    execFileSync(process.execPath, [
        cli,
        "ci",
        "--offline",
        "--ignore-scripts",
        "--include=dev",
        "--include=optional",
        "--no-audit",
        "--no-fund",
    ], { cwd: work, stdio: ["ignore", "ignore", "inherit"], timeout: 60000 });

    const require = createRequire(join(work, "package.json"));
    const esbuild = require("esbuild");
    if (esbuild.version !== locked.get("node_modules/esbuild")?.version) {
        throw new Error("Wrong bundler version");
    }
    return await esbuild.build({
        absWorkingDir: work,
        entryPoints: [ENTRY],
        outfile: OUTPUT,
        bundle: true,
        write: false,
        platform: "browser",
        format: "esm",
        target: "es2022",
        alias: {
            crypto: "./browser/webcrypto.mjs",
            "node:crypto": "./browser/webcrypto.mjs",
        },
        metafile: true,
        logLevel: "silent",
    });
}

async function candidate(work) {
    const lockBytes = await readFile(join(work, "package-lock.json"));
    const locked = readLock(lockBytes);
    const built = await compile(work, locked);
    const [module] = built.outputFiles;
    const output = built.metafile.outputs[OUTPUT];
    if (
        built.warnings.length || built.outputFiles.length !== 1 || !output ||
        output.imports.length ||
        /\bimport\s*\(/u.test(module.text) ||
        /sourceMappingURL=/u.test(module.text)
    ) throw new Error("Expected a single, self-contained browser module");

    const sources = {};
    const vendor = new Set();
    for (const file of Object.keys(built.metafile.inputs).sort()) {
        if (MODULES.includes(file)) {
            sources[file] = checksum(await readFile(join(work, file)));
            continue;
        }
        const match = /^node_modules\/(?:@[\w.-]+\/)?[\w.-]+(?=\/)/u.exec(file);
        if (!match || !locked.has(match[0])) {
            throw new Error(`Unlisted bundle input: ${file}`);
        }
        vendor.add(match[0]);
    }
    const packages = [];
    const licenses = [
        `ThreadDock\n${await readFile(join(REPOSITORY, "LICENSE"), "utf8")}`,
    ];
    for (const path of [...vendor].sort()) {
        const name = path.slice("node_modules/".length);
        const { version, integrity, license } = locked.get(path);
        packages.push({ name, version, integrity, license });
        licenses.push(
            `${name}@${version}\n${await readFile(
                join(work, path, "LICENSE"),
                "utf8",
            )}`,
        );
    }
    const notices = Buffer.from(licenses.join("\n\n"));
    const asset = module.contents;
    const manifest = {
        format: "threaddock.private-vault.browser-candidate.v1",
        entry: ENTRY,
        bundler: `esbuild@${locked.get("node_modules/esbuild").version}`,
        package_lock_sha256: checksum(lockBytes),
        sources,
        packages,
        content_security_policy: CSP,
        files: {
            [OUTPUT]: fileReceipt(asset),
            [LICENSES]: fileReceipt(notices),
        },
    };
    return {
        asset,
        notices,
        receipt: JSON.stringify(manifest, null, 2) + "\n",
    };
}

async function build(argument) {
    const target = await newDestination(argument);
    const work = await mkdtemp(join(tmpdir(), "threaddock-vault-build-"));
    try {
        await stageSources(work);
        const { asset, notices, receipt } = await candidate(work);
        // Creation is exclusive. A missing manifest marks an incomplete output.
        await mkdir(target, { mode: 0o700 });
        try {
            await writeFile(join(target, OUTPUT), asset, { flag: "wx" });
            await writeFile(join(target, LICENSES), notices, { flag: "wx" });
            await writeFile(join(target, "manifest.json"), receipt, {
                flag: "wx",
            });
        } catch (error) {
            await rm(target, { recursive: true, force: true });
            throw error;
        }
        console.log(`Vault candidate manifest SHA-256: ${checksum(receipt)}`);
    } finally {
        await rm(work, { recursive: true, force: true });
    }
}

await build(process.argv[2]);
