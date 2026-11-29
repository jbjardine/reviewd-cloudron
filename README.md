# Reviewd for Cloudron

[![Support](https://img.shields.io/badge/Support-Buy%20Me%20a%20Coffee-orange)](https://www.buymeacoffee.com/jbjardine)

Reviewd for Cloudron brings AI-assisted code review to self-managed GitLab. It packages [Reviewd](https://github.com/simion/reviewd) and the OpenAI Codex CLI as a Cloudron app: choose the projects to review, request a review or enable monitoring, and receive a summary and optional inline findings on the merge request.

## Install from Cloudron

1. In the Cloudron dashboard, open **Add custom app** and choose **Community app**.
2. Paste the Reviewd catalog URL and continue to the installation dialog.

   ```text
   https://raw.githubusercontent.com/jbjardine/reviewd-cloudron/main/CloudronVersions.json
   ```

3. Choose the app's address and access settings, then install Reviewd. Open the app and sign in with a Cloudron administrator or app operator account.

Cloudron uses the catalog's embedded manifest and picks up new package versions from the same URL. Updates follow the app's update policy. [Cloudron Community App installation](https://docs.cloudron.io/apps/#community-app) · [Reviewd releases](https://github.com/jbjardine/reviewd-cloudron/releases)

![Reviewd dashboard showing synthetic review activity](docs/images/reviewd-dashboard.png)

The web console is available in English and French. It manages GitLab access, Codex credentials, projects and review activity. Reviewd does not automatically approve or merge merge requests, or push code.

## What it does

- **Request reviews** of an open merge request in an enrolled project. A GitLab comment command can also be enabled per project.
- **Monitor selected projects** with one polling interval for up to ten enrolled projects. New installations start with monitoring stopped.
- **Manage access** with a shared GitLab group token or a dedicated project token. Connect a ChatGPT account for Codex, or explicitly choose an OpenAI API key.
- **Follow activity** in the console, including review status, publication problems and measured token usage. Missing usage measurements are identified as incomplete.

The first monitoring scan establishes a baseline of open merge requests; it does not review that existing set automatically. Draft merge requests and merge requests from forks are excluded from automatic collection. Reviews provide the diff and, when needed, relevant file context to Codex and OpenAI.

## Requirements

- A Cloudron server. The package declares Cloudron 10.0.0 as its minimum version. Historical qualification was performed on Cloudron 10.1.6.
- A self-managed GitLab instance accessible over HTTPS, and a group or project access token with the `api` scope and Reporter role on the selected projects. The bot must be able to post merge request comments.
- A ChatGPT account eligible for Codex, or an OpenAI API key configured explicitly. API usage is billed separately from a ChatGPT subscription. Fallback to the API is off by default.
- Cloudron administrator access to install the app, followed by a Cloudron administrator or app operator account to use the console.

## Start your first review

1. In **Settings**, choose **English** if needed. Open the **GitLab** card and use **Configure instance** to save the instance's HTTPS address.
2. Return to **Settings**, open the **ChatGPT** card, then choose **Connect ChatGPT**. Open the OpenAI page and enter the temporary device code. Choose **Check connection** to confirm Codex access. If you use an API key instead, choose **Add key** on the **OpenAI API** card in **Settings** and select it as the primary credential under **Codex credential order**.
3. In **Projects**, choose **Add a project**, then **With a project token**. Enter the full GitLab project path or HTTPS URL and its token, then choose **Add**. For several projects, use **Settings → GitLab → Add a group token** first. Then open **Projects → Add a project → Group catalog**, choose **Show projects**, select the projects and choose **Add**.
4. On **Home**, open **Review on request**, select the project and choose **View open MRs**. Select a merge request and choose **Request a review**. The collector can remain paused for this step.
5. To enable automatic reviews, turn on monitoring for the desired projects in **Projects**. The console shows the confirmed collection state and any access errors. You can pause collection from the same page.

## Upstream updates

The [upstream workflow](.github/workflows/upstream.yml) checks stable Reviewd and Codex CLI tags every Monday at 03:17 UTC. A new Codex CLI release triggers a candidate build with verified checksums. The workflow opens a pull request after the image passes validation. A new Reviewd release triggers a notice in Actions so the maintainer can review and test the downstream patches.

The release workflow publishes the validated image and catalog after the candidate lands on `main` with automatic publication enabled. Cloudron applies updates according to each installation's policy.

## Documentation

- [Operations, backups and restore](docs/OPERATIONS.md)
- [Cloudron catalog transition](docs/CATALOG-MIGRATION.md)
- [Changelog](CHANGELOG.md)

## License and third-party notices

The packaging code is available under the [MIT License](LICENSE). The package builds [Reviewd 0.8.0](https://github.com/simion/reviewd/tree/0ab1006eec0b233d0f8857118a55e8c64e9f6165) with downstream patches. Reviewd retains its [MIT license and copyright](LICENSES/Reviewd-MIT.txt). The bundled Codex CLI retains its [Apache License 2.0](LICENSES/Codex-Apache-2.0.txt) and [NOTICE](LICENSES/Codex-NOTICE.txt). The [console asset notices](cloudron/CARBONE-NOTICES.txt) cover the bundled icons and fonts.
