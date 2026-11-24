ssh -t drawback-web01 'sudo systemctl stop nextline-bot nextline-website nextline-admin' 
./copy-code.sh
ssh -t drawback-web01 '/opt/nextline/venv/bin/python -m pip install /opt/nextline/app && sudo systemctl restart nextline-bot nextline-website nextline-admin'
