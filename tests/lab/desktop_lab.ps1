# Rinari's desktop lab (idea-orbe.md §8): a window with real Windows controls
# (a text box, a password box, a check box, a list, a combo, a button) and a
# canvas without controls. It never takes the focus and stays off the
# taskbar; by default it opens beyond the left edge of every screen, where
# reading its controls and acting through them disturbs no one. `-OnScreen`
# puts it at the top-left of the main screen, for the real mouse and keyboard.
param([string]$Ready = '', [switch]$OnScreen)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @"
using System;
using System.Drawing;
using System.Windows.Forms;
public class RinariLab : Form {
  protected override bool ShowWithoutActivation { get { return true; } }
  public Label Status;
  public RinariLab() {
    Text = "Rinari lab";
    ShowInTaskbar = false;
    StartPosition = FormStartPosition.Manual;
    ClientSize = new Size(520, 400);
    FormBorderStyle = FormBorderStyle.FixedSingle;
    var nameLabel = new Label { Text = "Nombre", Location = new Point(12, 15), AutoSize = true };
    var name = new TextBox { Location = new Point(90, 12), Width = 200, AccessibleName = "Nombre" };
    var secretLabel = new Label { Text = "Clave", Location = new Point(12, 45), AutoSize = true };
    var secret = new TextBox { Location = new Point(90, 42), Width = 200, UseSystemPasswordChar = true, AccessibleName = "Clave" };
    var remember = new CheckBox { Text = "Recordarme", Location = new Point(12, 72), AutoSize = true };
    var color = new ComboBox { Location = new Point(12, 100), Width = 160, DropDownStyle = ComboBoxStyle.DropDownList, AccessibleName = "Color" };
    color.Items.AddRange(new object[] { "Rojo", "Verde", "Azul" });
    var fruits = new ListBox { Location = new Point(310, 12), Size = new Size(190, 120), AccessibleName = "Frutas" };
    for (int i = 1; i <= 30; i++) fruits.Items.Add("Fruta " + i);
    var send = new Button { Text = "Enviar", Location = new Point(12, 135), Width = 100 };
    Status = new Label { Text = "Listo", Location = new Point(130, 140), AutoSize = true };
    var canvas = new Panel { Location = new Point(12, 175), Size = new Size(496, 210), BackColor = Color.White, AccessibleName = "Lienzo" };
    send.Click += (s, e) => { Status.Text = "Enviado: " + name.Text; };
    remember.CheckedChanged += (s, e) => { Status.Text = remember.Checked ? "Recordar: si" : "Recordar: no"; };
    fruits.SelectedIndexChanged += (s, e) => { Status.Text = "Fruta: " + fruits.SelectedItem; };
    color.SelectedIndexChanged += (s, e) => { Status.Text = "Color: " + color.SelectedItem; };
    canvas.MouseClick += (s, e) => { Status.Text = "Lienzo: " + e.X + "," + e.Y; };
    canvas.MouseWheel += (s, e) => { Status.Text = "Rueda: " + e.Delta; };
    canvas.Paint += (s, e) => {
      e.Graphics.FillEllipse(Brushes.MediumVioletRed, 380, 120, 60, 60);
      e.Graphics.DrawString("Play", new Font("Segoe UI", 10), Brushes.White, 392, 140);
    };
    Controls.AddRange(new Control[] { nameLabel, name, secretLabel, secret, remember, color, fruits, send, Status, canvas });
  }
}
"@
$form = New-Object RinariLab
$screens = [System.Windows.Forms.SystemInformation]::VirtualScreen
if ($OnScreen) {
  $area = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
  $form.Location = New-Object System.Drawing.Point(($area.Left + 40), ($area.Top + 40))
} else {
  $form.Location = New-Object System.Drawing.Point(($screens.Left - $form.Width - 600), $screens.Top)
}
if ($Ready) { $form.Add_Shown({ Set-Content -Path $Ready -Value ([int64]$form.Handle) -Encoding ascii }) }
[System.Windows.Forms.Application]::Run($form)
