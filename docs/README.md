# DocuElevate Documentation

Welcome to the DocuElevate documentation. This directory contains comprehensive guides to help you install, configure, and use DocuElevate effectively.

## Available Documentation

### Getting Started
- [Run DocuElevate yourself](SelfHosting.md) - Quick start, lite or full, connecting your storage, AI choices, privacy, comparison
- [Setup Wizard Guide](SetupWizard.md) - First-run wizard walkthrough and initial configuration
- [User Guide](UserGuide.md) - How to use DocuElevate's features and interface
- [How search results are ranked](SearchRanking.md) - Keywords, meaning and bonuses, and how to inspect a result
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
  - [Box Setup](BoxSetup.md) - How to register the Box app and connect a Box account
  - [Amazon S3 Setup](AmazonS3Setup.md) - How to set up Amazon S3 integration
  - [Azure Storage Setup](AzureStorageSetup.md) - How to file documents in an Azure storage account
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

- [Contributing Guide](https://github.com/christianlouis/DocuElevate/blob/main/CONTRIBUTING.md) - How to contribute to DocuElevate development
- [License Information](https://github.com/christianlouis/DocuElevate/blob/main/LICENSE) - Apache License 2.0 details

## Support

If you need additional assistance beyond what's covered in these guides:

1. Check the [GitHub repository](https://github.com/christianlouis/DocuElevate) for updates and issues
2. Contact the developer through the information provided on the About page

## Screenshots

![Start page with task cards](images/start.png)
*Start page: what do you want to do today?*

![Split proposals for a scanned stack](images/split-proposals.png)
*Split proposals: one scan, four letters*

![Documents list](images/documents.png)
*Documents, named and tagged*

![Document detail with metadata and preview](images/document-detail.png)
*One document with its metadata and preview*
