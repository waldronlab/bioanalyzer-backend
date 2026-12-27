#!/bin/bash
# BioAnalyzer System Installation Script

set -e

echo "🧬 BioAnalyzer System Installation"
echo "=================================="

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

print_status() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Check if running as root
if [[ $EUID -eq 0 ]]; then
    print_warning "Running as root. This will install BioAnalyzer system-wide."
    INSTALL_DIR="/usr/local/bin"
    SYSTEM_INSTALL=true
else
    print_status "Installing BioAnalyzer for current user."
    INSTALL_DIR="$HOME/.local/bin"
    SYSTEM_INSTALL=false
fi

# Create installation directory
print_status "Creating installation directory: $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"

# Get the current directory (BioAnalyzer-Backend)
CURRENT_DIR=$(pwd)
print_status "BioAnalyzer package directory: $CURRENT_DIR"

# Check if we're in the right directory
if [[ ! -f "scripts/cli.py" ]] || [[ ! -f "BioAnalyzer" ]]; then
    print_error "Please run this script from the BioAnalyzer-Backend directory"
    exit 1
fi

# Install the BioAnalyzer command
print_status "Installing BioAnalyzer command..."
cp BioAnalyzer "$INSTALL_DIR/"
chmod +x "$INSTALL_DIR/BioAnalyzer"

# Create a wrapper script that sets the correct path
cat > "$INSTALL_DIR/bioanalyzer" << EOF
#!/bin/bash
# BioAnalyzer wrapper script

export BIOANALYZER_PATH="$CURRENT_DIR"
exec "$INSTALL_DIR/BioAnalyzer" "\$@"
EOF

chmod +x "$INSTALL_DIR/bioanalyzer"

# Add to PATH if not already there
if [[ ":$PATH:" != *":$INSTALL_DIR:"* ]]; then
    print_status "Adding $INSTALL_DIR to PATH..."
    
    if [[ $SYSTEM_INSTALL == true ]]; then
        # System-wide installation
        echo "export PATH=\"\$PATH:$INSTALL_DIR\"" >> /etc/environment
        print_warning "Please log out and log back in for PATH changes to take effect"
    else
        # User installation
        SHELL_CONFIG=""
        if [[ -f "$HOME/.bashrc" ]]; then
            SHELL_CONFIG="$HOME/.bashrc"
        elif [[ -f "$HOME/.zshrc" ]]; then
            SHELL_CONFIG="$HOME/.zshrc"
        elif [[ -f "$HOME/.profile" ]]; then
            SHELL_CONFIG="$HOME/.profile"
        fi
        
        if [[ -n "$SHELL_CONFIG" ]]; then
            echo "export PATH=\"\$PATH:$INSTALL_DIR\"" >> "$SHELL_CONFIG"
            print_status "Added to PATH in $SHELL_CONFIG"
            print_warning "Please run 'source $SHELL_CONFIG' or restart your terminal"
        else
            print_warning "Could not find shell configuration file. Please add $INSTALL_DIR to your PATH manually."
        fi
    fi
fi

# Create desktop entry for GUI applications
if command -v xdg-desktop-menu &> /dev/null; then
    print_status "Creating desktop entry..."
    
    DESKTOP_DIR="$HOME/.local/share/applications"
    mkdir -p "$DESKTOP_DIR"
    
    cat > "$DESKTOP_DIR/bioanalyzer.desktop" << EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=BioAnalyzer CLI
Comment=Finds PubMed papers likely to be curatable into BugSigDB
Exec=$INSTALL_DIR/BioAnalyzer fields
Icon=applications-science
Terminal=true
Categories=Science;Biology;
EOF
    
    chmod +x "$DESKTOP_DIR/bioanalyzer.desktop"
    print_success "Desktop entry created"
fi

# From here on this script drives the actual running application (not just
# the CLI shim above), so a single failure shouldn't silently abort with a
# raw `set -e` bash error - each step below is explicitly checked and
# reports its own success/failure, letting the script reach the summary
# either way.
export BIOANALYZER_PATH="$CURRENT_DIR"
RUN_CLI="$INSTALL_DIR/BioAnalyzer"

# .env: never overwrite an existing one (it may hold real API keys already).
if [[ ! -f "$CURRENT_DIR/.env" ]]; then
    if [[ -f "$CURRENT_DIR/.env.example" ]]; then
        print_status "No .env found - creating one from .env.example."
        cp "$CURRENT_DIR/.env.example" "$CURRENT_DIR/.env"
        print_warning "Edit $CURRENT_DIR/.env and set at least NCBI_API_KEY, EMAIL,"
        print_warning "and one LLM key (GEMINI_API_KEY is cheapest/default) before continuing."
        print_warning "Re-run this script (or 'BioAnalyzer start') once .env is filled in."
        ENV_READY=false
    else
        print_warning "No .env or .env.example found - skipping Docker build/start."
        print_warning "Create $CURRENT_DIR/.env (see docs/SETUP_GUIDE.md) and re-run."
        ENV_READY=false
    fi
else
    print_status "Found existing .env - leaving it untouched."
    ENV_READY=true
fi

if [[ "${ENV_READY:-false}" == true ]]; then
    if command -v docker &> /dev/null; then
        print_status "Building BioAnalyzer containers (this can take a few minutes)..."
        if "$RUN_CLI" build; then
            print_status "Starting BioAnalyzer (API + Redis)..."
            if "$RUN_CLI" start; then
                print_success "BioAnalyzer is up at http://localhost:8000"
            else
                print_warning "Build succeeded but start failed - see the container logs above."
                print_warning "Retry any time with: BioAnalyzer start"
            fi
        else
            print_warning "Docker build failed - see the output above."
            print_warning "Retry any time with: BioAnalyzer build"
        fi
    else
        print_warning "Docker not found - skipping build/start."
        print_warning "Install Docker, then run: BioAnalyzer build && BioAnalyzer start"
    fi
fi

# Local ontology store: optional (grounding degrades gracefully to live OLS
# lookups without it - see app/normalization/grounding/tiering.py's module
# docstring) but a real sync is a one-time, multi-hour download for the
# largest ontologies, so this only reports status and points at the sync
# script rather than running it automatically.
ONTOLOGY_DB="$CURRENT_DIR/ontology_store/ontology_store.db"
if [[ -s "$ONTOLOGY_DB" ]]; then
    print_success "Local ontology store found: $ONTOLOGY_DB"
else
    print_warning "No local ontology store at $ONTOLOGY_DB yet."
    print_warning "BioAnalyzer works without it (falls back to live OLS lookups per-term),"
    print_warning "but a synced local store is faster and works fully offline. To sync:"
    print_warning "  python scripts/ontology_sync.py --all --db-path ontology_store/ontology_store.db"
    print_warning "(this downloads and projects several real ontologies; expect it to take"
    print_warning "a while the first time, longest for NCBITaxon)."
fi

echo ""
print_status "Verifying the BioAnalyzer command itself..."
if "$RUN_CLI" fields > /dev/null 2>&1; then
    print_success "BioAnalyzer command installed successfully!"
else
    print_warning "Installation completed but the 'fields' command needs a running API."
    print_warning "Once BioAnalyzer is started, verify with: BioAnalyzer status"
fi

echo ""
echo "🎉 Installation Complete!"
echo "========================"
echo ""
echo "BioAnalyzer is now available as:"
echo "  • BioAnalyzer (main command)"
echo "  • bioanalyzer (alternative command)"
echo ""
echo "Usage examples:"
echo "  BioAnalyzer fields"
echo "  BioAnalyzer analyze 12345678"
echo "  BioAnalyzer analyze --batch 12345678,87654321"
echo "  BioAnalyzer analyze --file pmids.txt"
echo ""
echo "Installation location: $INSTALL_DIR"
echo "Package directory: $CURRENT_DIR"
echo ""

if [[ $SYSTEM_INSTALL == true ]]; then
    print_warning "System-wide installation completed."
    print_warning "All users can now use the BioAnalyzer command."
else
    print_status "User installation completed."
    print_status "Only the current user can use the BioAnalyzer command."
fi

print_success "BioAnalyzer is ready to use! 🧬"
