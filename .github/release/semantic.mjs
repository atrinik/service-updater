// Copyright (c) 2026 Atrinik contributors. MIT licensed.
// Runs the semantic-release engine with only the plugins named in the config.
// The `semantic-release` wrapper package also installs its default npm and
// GitHub plugins; the npm plugin brings the whole npm CLI and its bundled
// dependencies, which this repository never runs.
import semanticReleaseCore, {getLogger, resolveConfig, resolveEnvCi} from '@semantic-release/core';

export default async function semanticRelease(runtimeOptions = {}, {
  cwd = process.cwd(), env = process.env, stdout = process.stdout, stderr = process.stderr,
} = {}) {
  const envCi = resolveEnvCi({env, cwd});
  const noCi = Boolean(runtimeOptions.noCi || runtimeOptions.ci === false);
  // The wrapper's CI guards: never release from a pull request, only dry-run outside CI.
  if (envCi.isCi && envCi.isPr && !noCi) return false;
  const options = !envCi.isCi && !noCi && !runtimeOptions.dryRun ? {...runtimeOptions, dryRun: true} : runtimeOptions;
  const context = {cwd, env, stdout, stderr, envCi, logger: getLogger({stdout, stderr})};
  const {options: resolved, plugins} = await resolveConfig(context, options, {buildPlugins: true});
  context.options = resolved;
  return semanticReleaseCore({context, plugins});
}
