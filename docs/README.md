# DocuElevate Documentation

Welcome to the DocuElevate documentation. This directory contains comprehensive guides to help you install, configure, and use DocuElevate effectively.

## Available Documentation

### Getting Started
- [Setup Wizard Guide](SetupWizard.md) - First-run wizard walkthrough and initial configuration
- [User Guide](UserGuide.md) - How to use DocuElevate's features and interface
- [Browser Extension](BrowserExtension.md) - Send PDFs from your browser to DocuElevate, by click or automatically

### Deployment
- [Deployment Guide](DeploymentGuide.md) - Docker Compose and Kubernetes/Helm deployment
- [Kubernetes Deployment Guide](KubernetesDeployment.md) - Detailed Kubernetes/Helm reference
- [Production Readiness Guide](ProductionReadiness.md) - Checklist to go from "it works" to production-hardened

### Configuration
- [Configuration Overview](ConfigurationMaster.md) - Overview of configuration options, including:
  - [Configuration Guide](ConfigurationGuide.md) - Complete list of all available configuration parameters
  - [Settings Management](SettingsManagement.md) - Web-based settings UI and API reference
  - [Database Configuration](DatabaseConfiguration.md) - SQLite, PostgreSQL, migrations, and optimization
  - [Google Drive Setup](GoogleDriveSetup.md) - How to set up Google Drive integration
  - [Dropbox Setup](DropboxSetup.md) - How to set up Dropbox integration
  - [OneDrive Setup](OneDriveSetup.md) - How to set up Microsoft OneDrive/Graph integration
  - [SharePoint Setup](SharePointSetup.md) - How to set up Microsoft SharePoint Online integration
  - [Amazon S3 Setup](AmazonS3Setup.md) - How to set up Amazon S3 integration
  - [Evernote Setup](EvernoteSetup.md) - How to set up Evernote note creation
  - [Authentication Setup](AuthenticationSetup.md) - How to set up user authentication
  - [Notifications Setup](NotificationsSetup.md) - How to set up system notifications

### Security
- [Credential Rotation Guide](CredentialRotationGuide.md) - Procedures for rotating API keys, passwords, and OAuth tokens

### Reference
- [API Documentation](API.md) - Complete API reference for developers
- [Configuration Troubleshooting](ConfigurationTroubleshooting.md) - Solutions to common configuration issues
- [Troubleshooting](Troubleshooting.md) - General troubleshooting and solutions to common issues
- [Licensing & Compliance](LicensingCompliance.md) - License information and third-party dependency compliance

## Additional Resources

- [OAuth provider submissions](OAuthProviderSubmissionGuide.md) - Evidence-based preparation for Apple, Google, Dropbox and Microsoft, including scopes, redirects, reviewer evidence and the iCloud limitation.

- [Contributing Guide](../CONTRIBUTING.md) - How to contribute to DocuElevate development
- [License Information](../LICENSE) - Apache License 2.0 details

## Support

If you need additional assistance beyond what's covered in these guides:

1. Check the [GitHub repository](https://github.com/christianlouis/document-processor) for updates and issues
2. Contact the developer through the information provided on the About page

## Screenshots

![Upload Interface](upload-view.png)
*DocuElevate's upload interface*

![Files View](files-view.png)
*Document management interface*

![Status View](status-view.png)
*System management interface*

![Workflow Diagram](workflow-diagram.png)
*DocuElevate processing workflow*
