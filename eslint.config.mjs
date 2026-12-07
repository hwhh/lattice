import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  globalIgnores([
    ".next/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
    // uv's project environment for tests/reference/run.sh: installed packages, like node_modules.
    ".venv/**",
  ]),
  {
    files: ["src/contract/**/*.ts"],
    rules: {
      "import/no-restricted-paths": [
        "error",
        {
          basePath: import.meta.dirname,
          zones: [
            {
              target: "./src/contract",
              from: ".",
              except: ["./src/contract", "./node_modules"],
            },
          ],
        },
      ],
    },
  },
]);

export default eslintConfig;
