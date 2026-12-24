# Setting up Azure Storage

DocuElevate can file documents as blobs in a container of your own Azure storage account. No setting of the operator is
needed.

## Prepare the storage account

1. Open your storage account in the [Azure portal](https://portal.azure.com) and create a **container**, for example
   `documents`. Leave the anonymous access off.
2. Get the access data. There are two ways:
   - **Shared access signature (recommended).** Open the container, then **Shared access tokens**. Choose the permissions
     **Create** and **Write**, and also **List** if DocuElevate should check the connection and look at your folders. Choose
     an end date, note it in your calendar, and copy the token or the address.
   - **Access key.** Open **Access keys** in the storage account and copy a key. It opens the whole storage account, not
     only this container.

## Connect it

1. Open **Sources and destinations** and click **Set up** at **Azure Storage**.
2. Enter the name of the storage account, without an address, and the name of the container.
3. Enter a folder, or leave it empty. [Folder templates](FolderTemplates.md) such as `Post/{Eingangsjahr}` work.
4. Paste the key, the signature or the whole connection string, and test the connection. The test writes nothing.

## Good to know

- A document with the same name in the same folder replaces the earlier one. Switch on **versioning** or **soft delete** in
  the storage account to keep earlier ones.
- When a signature ends, the destination pauses. Enter a new one, and the waiting documents are sent.
- Storage accounts with a firewall must allow the address of the DocuElevate server.
- Only accounts of the public Azure cloud work (`<account>.blob.core.windows.net`).
- The access data is stored encrypted and is never shown again.
- Azure Storage is a destination. It cannot be watched for new documents, and the tool that cleans up junk documents at
  destinations leaves it out.
