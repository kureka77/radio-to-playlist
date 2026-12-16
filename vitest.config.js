import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // worktrees/ holds local Archon checkouts with their own copies of the tests;
    // without this, npm test runs every copy and the count no longer means this tree.
    // Spread configDefaults so node_modules etc. stay excluded too.
    exclude: [...configDefaults.exclude, "worktrees/**"],
    coverage: {
      provider: "v8",
      include: ["static/utils.js"],
      reporter: ["text"],
    },
  },
});
