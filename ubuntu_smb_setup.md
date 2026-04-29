# Ubuntu 24.04 HRMS Deployment & SMB Setup Guide

The HRMS application has been updated to automatically support native Ubuntu pathing along with your SMB network share.

To deploy this correctly on Ubuntu 24.04, you must mount your Windows SMB file server natively into the Ubuntu filesystem so that the application can read/write files seamlessly.

## Step 1: Install Required Utilities

First, install the necessary CIFS (Common Internet File System) utilities to mount SMB shares.

```bash
sudo apt update
sudo apt install cifs-utils -y
```

## Step 2: Create the Mount Directory

Create the default folder where the HRMS will look for the file share.

```bash
sudo mkdir -p /mnt/hrms_storage
```

## Step 3: Mount the SMB Share

To manually mount it for testing, use the following command (replace `your_username` with your domain username):

```bash
sudo mount -t cifs //10.30.3.18/it/hrms_storage /mnt/hrms_storage -o username=your_username,uid=1000,gid=1000,dir_mode=0775,file_mode=0664
```
It will prompt you for your password. **Note:** Ensure you map `uid=1000` (or whichever user runs the Flask application) so the app has write permissions.

## Step 4: Make the Mount Persistent (Auto-Mount on Reboot)

To ensure your SMB share stays mounted when the Ubuntu server reboots:

1. Create a secure credentials file so you don't expose your password in plain text:
   ```bash
   sudo nano /etc/smbcredentials
   ```

2. Add your SMB username and password to this file:
   ```text
   username=your_username
   password=your_password
   # domain=your_domain  (Uncomment and set if required)
   ```

3. Secure the credentials file:
   ```bash
   sudo chmod 600 /etc/smbcredentials
   ```

4. Edit the File System Table:
   ```bash
   sudo nano /etc/fstab
   ```

5. Add the following line to the end of your `/etc/fstab` file:
   ```text
   //10.30.3.18/it/hrms_storage /mnt/hrms_storage cifs credentials=/etc/smbcredentials,uid=1000,gid=1000,dir_mode=0775,file_mode=0664,iocharset=utf8,vers=3.0,noperm 0 0
   ```

6. Test the fstab entry to ensure there are no errors:
   ```bash
   sudo mount -a
   ```

## Step 5: Start the Application

If you haven't explicitly set `FILE_SERVER_BASE` in your `.env` file, the application will automatically default to `/mnt/hrms_storage` on Linux systems. 

You can start the Flask application via Supervisor, gunicorn, or `python app.py`. It should now handle all files safely via the mounted storage directory!
